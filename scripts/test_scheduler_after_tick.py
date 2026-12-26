#!/usr/bin/env python3
"""The scheduler's end-of-pass work has one place: Scheduler._after_tick.

The scheduler loop is the one thing that runs on its own whatever else
is configured — no Telegram poll, no Discord, no Web UI needed. So far
it ends every pass by giving held notifications their next go
(notify_retry.flush, #66) inline, right before its 30 s sleep. The queue
sweep (Q13) has to hang off the same spot, and on installs without a
Telegram poll loop it is the only spot there is. Moving the whole loop
for that would be a far bigger change than it needs, so the end of a
pass gets a method of its own and the scheduler gets the engine.

Driven here:

- the engine: passed in, or taken from the bot when not (main.py passes
  it; the older three-argument call keeps working);
- `_after_tick` itself: flushes once, and a flush that raises stays in
  the scheduler's log rather than ending the thread. Since S8 the flush
  runs on the scheduler's outbox, not on the loop's thread (a resend to
  a dead channel takes a plugin's full retries); this procedure waits
  for the outbox where it reads what the flush did;
- the real `_run`, with the clock and the sleep stood in for: every pass
  goes through `_after_tick`, and the flush happens before that pass's
  sleep, not after it;
- the two ways out of a round that skip `_after_tick`, pinned as
  measured: the cron minute in maintenance mode (sleeps and goes round
  early; started at :40, two passes in a row land in a cron minute) and
  an applied self-update (the loop ends when it looks next; here the
  pass is over before the round gets to `_after_tick`), each next to
  the same pass without that reason, which does reach it;
- read as a tree: the loop's last two statements are `self._after_tick()`
  and `time.sleep(30)`, the flush sits in `_flush_held` alone, and
  `_after_tick` is the one place that hands it to the outbox.

Exits non-zero on any failure.
"""
import ast
import contextlib
import io
import os
import sys
import tempfile
import types
from datetime import datetime, timedelta

import srcslice

HERE = os.path.dirname(__file__)
APP = os.path.join(HERE, "..", "app")
sys.path.insert(0, APP)

import notify_retry                                          # noqa: E402
import scheduler                                             # noqa: E402
import weekly_report                                         # noqa: E402

checks = {}


def check(label, ok, why=""):
    checks[label] = bool(ok)
    if not ok and why:
        print(f"      → {label}: {why}")


def _config(tmp):
    return types.SimpleNamespace(
        cron_schedule="0 0 31 2 *",          # never: no cron tick interferes
        monitor_enabled=False,
        disk_check_interval_seconds=300,
        monitor_interval_seconds=60,
        maintenance_file=os.path.join(tmp, "maintenance.json"),
        auto_selfupdate=False,
        auto_cleanup=False,
        language="en")


_tmp = tempfile.mkdtemp()
_MISSING = object()

# ── which engine the scheduler holds ─────────────────────────────────
engine_a = object()
engine_b = object()

s1 = scheduler.Scheduler(_config(_tmp), object(),
                         types.SimpleNamespace(engine=engine_a))
got = srcslice.attr(s1, "engine", label="Scheduler.engine")
check("a bot that carries an engine hands it to the scheduler",
      got is engine_a, f"got {got!r}")

try:
    s2 = scheduler.Scheduler(_config(_tmp), object(),
                             types.SimpleNamespace(engine=engine_a),
                             engine=engine_b)
except TypeError as e:
    s2 = None
    print(f"      → Scheduler(engine=…): {e}")
got = None if s2 is None else getattr(s2, "engine", _MISSING)
check("an engine passed in wins over the bot's", got is engine_b,
      f"got {got!r}")

s3 = scheduler.Scheduler(_config(_tmp), object(), object())
got = getattr(s3, "engine", _MISSING)
check("a bot without an engine leaves the scheduler without one",
      got is None, f"got {got!r}")

# ── _after_tick on its own ───────────────────────────────────────────
events = []
_real_flush = notify_retry.flush


def _flush_rec(*a, **k):
    events.append("flush")
    return (0, 0)


def _flush_boom(*a, **k):
    events.append("flush")
    raise RuntimeError("network still down")


def _settle(s):
    """Wait for what the pass handed to the scheduler's outbox."""
    box = getattr(s, "_outbox", None)
    if box is not None:
        box.drain(10)


tick = srcslice.attr(s3, "_after_tick", label="Scheduler._after_tick")
notify_retry.flush = _flush_rec
try:
    if tick is not None:
        tick()
        _settle(s3)
finally:
    notify_retry.flush = _real_flush
check("_after_tick gives held notifications their next go, once",
      tick is not None and events == ["flush"], f"events {events}")

events.clear()
raised = None
log = io.StringIO()
notify_retry.flush = _flush_boom
try:
    with contextlib.redirect_stdout(log):
        if tick is not None:
            tick()
            _settle(s3)
except Exception as e:
    raised = e
finally:
    notify_retry.flush = _real_flush
check("a flush that raises does not escape _after_tick",
      tick is not None and raised is None and events == ["flush"],
      f"raised {raised!r}, events {events}")
check("…and it says so in the log",
      tick is not None and "Notify retry error: network still down"
      in log.getvalue(), f"log {log.getvalue()!r}")


# ── through the real loop ────────────────────────────────────────────
_BASE = datetime(2026, 11, 20, 12, 0, 0)


def run_loop(passes, spy_tick=False, flush=_flush_rec, cfg=None,
             checker=None, bot=None, log=None, base=_BASE):
    """Run `_run` for `passes` passes of its 30 s sleep and return what
    happened, in order: "tick" (when spied), "flush", "sleep".

    The wall clock is stood in too: the first pass is at `base`
    (12:00:00 unless the caller says otherwise) and every sleep moves it
    on, so a cron minute lands where the caller puts it."""
    clk = {"t": 1000.0, "n": 0}

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return base + timedelta(seconds=clk["t"] - 1000.0)

    s = scheduler.Scheduler(cfg or _config(_tmp),
                            object() if checker is None else checker,
                            object() if bot is None else bot)
    s._check_disk_space = lambda: None
    # The cron minute's pass runs on a worker thread of its own. Here
    # the loop waits for it right after starting it, so the pass's
    # events come before the rest of that round, in the order they had
    # while the pass ran on the loop's thread. The pass beside the
    # round is scripts/test_scheduler_offthread.py.
    real_tick = s._tick

    def _tick_then_wait(minute):
        got = real_tick(minute)
        worker = getattr(s, "_worker", None)
        if worker is not None:
            worker.join(10)
            if worker.is_alive():
                events.append("the pass did not end")
        return got
    s._tick = _tick_then_wait
    if spy_tick:
        real = srcslice.attr(s, "_after_tick", label="Scheduler._after_tick")

        def _spy():
            events.append("tick")
            if real is not None:
                real()
        s._after_tick = _spy

    def fake_sleep(sec):
        # What this pass handed to the outbox has gone by the time a
        # real 30 s sleep is over.
        _settle(s)
        events.append(f"sleep {sec}")
        clk["t"] += sec
        clk["n"] += 1
        if clk["n"] >= passes:
            s.running = False

    saved = (scheduler.time, weekly_report.maybe_send_weekly_report,
             notify_retry.flush, scheduler.datetime)
    scheduler.datetime = _Clock
    scheduler.time = types.SimpleNamespace(
        monotonic=lambda: clk["t"], sleep=fake_sleep, time=lambda: clk["t"])
    weekly_report.maybe_send_weekly_report = lambda *a, **k: False
    notify_retry.flush = flush
    s.running = True
    crashed = None
    try:
        with contextlib.redirect_stdout(log if log is not None
                                        else io.StringIO()):
            s._run()
            # What the last pass handed to the outbox, before the stand-ins
            # go: a flush posted on the way out (no sleep behind it) was
            # otherwise a race with this `finally`, and the ratchet run of
            # 30.11. once kept "self-update leaves without _after_tick"
            # green with _after_tick put back on that exit.
            _settle(s)
    except Exception as e:
        crashed = e
    finally:
        (scheduler.time, weekly_report.maybe_send_weekly_report,
         notify_retry.flush, scheduler.datetime) = saved
    return crashed


events.clear()
crashed = run_loop(3)
check("every pass of the loop flushes, before its sleep",
      crashed is None and events == ["flush", "sleep 30"] * 3,
      f"crashed {crashed!r}, events {events}")

events.clear()
crashed = run_loop(3, spy_tick=True)
check("…and it gets there through _after_tick",
      crashed is None and events == ["tick", "flush", "sleep 30"] * 3,
      f"crashed {crashed!r}, events {events}")

events.clear()
crashed = run_loop(3, flush=_flush_boom)
check("a flush that keeps raising does not stop the loop",
      crashed is None and events == ["flush", "sleep 30"] * 3,
      f"crashed {crashed!r}, events {events}")

# ── the two ways out of a pass that skip _after_tick ─────────────────
# Measured on the old inline flush and on _after_tick alike; pinned here
# so that work hung off _after_tick (the queue sweep, Q13) does not
# inherit either skip without anybody saying so. A cron of every minute
# makes the first pass (12:00:00) and the third (12:01:00) cron minutes;
# the second (12:00:30) is the same minute again and runs no check.
class _Checker:
    def check_all(self):
        events.append("check")
        return []


class _Bot:
    def __init__(self, applied):
        self.applied = applied

    def check_selfupdate_auto(self, defer_check=False):
        events.append("selfupdate")
        return self.applied


_mtmp = tempfile.mkdtemp()
_mcfg = _config(_mtmp)
_mcfg.cron_schedule = "* * * * *"
with open(_mcfg.maintenance_file, "w", encoding="utf-8") as f:
    f.write('{"until": "forever"}')
events.clear()
_mlog = io.StringIO()
crashed = run_loop(3, cfg=_mcfg, checker=_Checker(), log=_mlog)
check("a cron minute in maintenance mode sleeps without _after_tick",
      crashed is None
      and events == ["sleep 30", "flush", "sleep 30", "sleep 30"],
      f"crashed {crashed!r}, events {events}")
check("…and says it skipped, once per cron minute",
      _mlog.getvalue().count("skipped — maintenance mode active") == 2,
      f"log {_mlog.getvalue()!r}")

# The skip lasts as long as the cron minute does, not one pass: a pass
# that starts at :30 or later has its next pass in a new minute, which
# skips too. Started at 12:00:40, the passes at 12:00:40 and 12:01:10
# both skip and the first flush is at 12:01:40, 60 s after the first
# pass. Measured the same on the tree before _after_tick existed.
events.clear()
_mlog = io.StringIO()
crashed = run_loop(4, cfg=_mcfg, checker=_Checker(), log=_mlog,
                   base=datetime(2026, 11, 20, 12, 0, 40))
check("…and started at :40, two passes in a row skip it",
      crashed is None
      and events == ["sleep 30", "sleep 30", "flush", "sleep 30",
                     "sleep 30"],
      f"crashed {crashed!r}, events {events}")
check("…and says it skipped once per cron minute: 12:00, 12:01, 12:02",
      _mlog.getvalue().count("skipped — maintenance mode active") == 3
      and "12:00 skipped" in _mlog.getvalue()
      and "12:01 skipped" in _mlog.getvalue()
      and "12:02 skipped" in _mlog.getvalue(),
      f"log {_mlog.getvalue()!r}")

_ncfg = _config(tempfile.mkdtemp())
_ncfg.cron_schedule = "* * * * *"
events.clear()
crashed = run_loop(3, cfg=_ncfg, checker=_Checker())
check("…while the same cron minutes out of maintenance check and then "
      "reach _after_tick",
      crashed is None and events == ["check", "flush", "sleep 30",
                                     "flush", "sleep 30",
                                     "check", "flush", "sleep 30"],
      f"crashed {crashed!r}, events {events}")

_scfg = _config(tempfile.mkdtemp())
_scfg.cron_schedule = "* * * * *"
_scfg.auto_selfupdate = True
events.clear()
crashed = run_loop(3, cfg=_scfg, checker=_Checker(), bot=_Bot(True))
check("an applied self-update leaves the loop without _after_tick",
      crashed is None and events == ["selfupdate"],
      f"crashed {crashed!r}, events {events}")

events.clear()
crashed = run_loop(1, cfg=_scfg, checker=_Checker(), bot=_Bot(False))
check("…while one that is not applied checks and reaches _after_tick",
      crashed is None
      and events == ["selfupdate", "check", "flush", "sleep 30"],
      f"crashed {crashed!r}, events {events}")

# ── read as a tree ───────────────────────────────────────────────────
# Driving proves the order on the passes this procedure runs. The tree
# says it holds for the loop as written, and that the flush did not stay
# behind as a second copy next to the call.
_src = open(os.path.join(APP, "scheduler.py"), encoding="utf-8").read()
_tree = ast.parse(_src)
_cls = next((n for n in _tree.body
             if isinstance(n, ast.ClassDef) and n.name == "Scheduler"), None)
_methods = {} if _cls is None else {
    n.name: n for n in _cls.body if isinstance(n, ast.FunctionDef)}


def _is_call(stmt, owner, attr):
    return (isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Call)
            and isinstance(stmt.value.func, ast.Attribute)
            and stmt.value.func.attr == attr
            and isinstance(stmt.value.func.value, ast.Name)
            and stmt.value.func.value.id == owner)


_run_fn = _methods.get("_run")
_loop = None if _run_fn is None else next(
    (n for n in ast.walk(_run_fn) if isinstance(n, ast.While)
     and ast.unparse(n.test) == "self.running"), None)
_tail = [] if _loop is None else _loop.body[-2:]
_tail_ok = (len(_tail) == 2
            and _is_call(_tail[0], "self", "_after_tick")
            and _is_call(_tail[1], "time", "sleep")
            and [ast.unparse(a) for a in _tail[1].value.args] == ["30"])
check("the loop ends a pass with self._after_tick(), then time.sleep(30)",
      _tail_ok, f"tail {[ast.unparse(t) for t in _tail]}")

_flushers = []
for name, fn in _methods.items():
    for sub in ast.walk(fn):
        if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "flush"
                and ast.unparse(sub.func.value) == "notify_retry"):
            _flushers.append(name)
check("the scheduler flushes in _flush_held and nowhere else",
      _flushers == ["_flush_held"], f"flush called from {_flushers}")
_posters = []
for name, fn in _methods.items():
    for sub in ast.walk(fn):
        if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "_post" and sub.args
                and ast.unparse(sub.args[0]) == "self._flush_held"):
            _posters.append(name)
check("…and only _after_tick hands it to the outbox",
      _posters == ["_after_tick"], f"posted from {_posters}")

# ── main.py hands the scheduler its engine ───────────────────────────
_msrc = open(os.path.join(APP, "main.py"), encoding="utf-8").read()
_calls = [n for n in ast.walk(ast.parse(_msrc))
          if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
          and n.func.id == "Scheduler"]
check("main.py builds the scheduler once",
      len(_calls) == 1, f"{len(_calls)} Scheduler(...) calls")
check("…and passes it the engine it built",
      len(_calls) == 1 and any(
          k.arg == "engine" and isinstance(k.value, ast.Name)
          and k.value.id == "engine" for k in _calls[0].keywords),
      "" if len(_calls) != 1 else f"keywords "
      f"{[k.arg for k in _calls[0].keywords]}")

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
