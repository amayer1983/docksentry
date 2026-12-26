#!/usr/bin/env python3
"""The scheduled pass, decided in one place (core split, K5).

Three things moved, none of them should change what a pass does:

- which of a host's updates go in unattended (the `docksentry.auto`
  label, the per-host auto-update list, AUTO_UPDATE_ALL, maintenance
  windows, the update policy, the image age) was worked out inside
  Telegram's `handle_autoupdates`; it is `auto_select.select` now, and
  the bot says what came out of it;
- the hosts a pass walks are `container_flags.targets_for`'s answer to a
  read with no host named (`HostRegistry.checkers`), the rule /check
  follows in the chats;
- the cron minute's pass is one method (`Scheduler._tick`, since
  beta.4 `_run_pass`, which `_tick` starts on a worker thread), and it
  walks the hosts with `_walk_hosts`, the same walk the pass resumed
  after a self-update takes; `_run` keeps the loop and its own state.

GOLDEN holds what the old code did, generated with `--snapshot` on
467d45d: `handle_autoupdates` over a matrix of batches (every gate, two
hosts, a busy lock, no checker, duplicates), with the order in which it
asked labels, stores, windows, policy and age, what it updated, what it
said and what it left pending; and the real `_run` over cron passes
(one host with and without a registry, three hosts with a timeout, a
broken daemon and a batch that raises, maintenance, a self-update
applied and one that raised, cleanup after the pass or not) plus the
resumed pass, each with what it checked, handed on, held, said and
logged, and what the memory of dead hosts holds afterwards. The loop
rows wait for the pass's worker right after it is started
(`_pass_first`), and with that they are the lines of 467d45d unchanged:
moving the pass to its own thread changed nothing a pass does or says.
The rest
drives the new pieces with hand values and checks that neither
Telegram nor the loop keeps a copy of what moved.

`--snapshot` prints the GOLDEN table for the tree it runs on.
"""
import ast
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import types
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, "..", "app")
sys.path.insert(0, HERE)
sys.path.insert(0, APP)

import srcslice                                              # noqa: E402

import hosts                                                 # noqa: E402
import notify_retry                                          # noqa: E402
import scheduler                                             # noqa: E402
import update_window                                         # noqa: E402
import weekly_report                                         # noqa: E402
from i18n import get_translator                              # noqa: E402
from telegram_bot import TelegramBot                         # noqa: E402

checks = {}


def check(label, ok, why=""):
    checks[label] = bool(ok)
    if not ok and why:
        print(f"      → {label}: {why}")


def _try(label, fn):
    """Run one group of checks; a raise is a red check, not a traceback."""
    try:
        fn()
    except Exception as e:                       # noqa: BLE001
        checks[f"{label} (raised {type(e).__name__}: {e})"] = False


T = get_translator("en")


# ── handle_autoupdates: which updates go in unattended ───────────────
#
# Containers, by what decides them (local unless the key says nas/):
#   a      on the local auto-update list
#   b      label auto=true, on no list
#   c      label auto=false, on the list
#   d      the label lookup raises, on the list
#   e      on no list, no label
#   f      on the list, its window closed
#   g      on the list, the policy caps it
#   h      on the list, too fresh
#   i      on the list, policy and age both object
#   nas/j  on nas's list
#   nas/a  `a` on nas, which nas's list does not hold
LABELS = {"b": True, "c": False, "d": "raise"}
LISTS = {"local": {"a", "c", "d", "f", "g", "h", "i"}, "nas": {"j"}}
WINDOWS = {"local": {"f": "closed", "a": "open"}, "nas": {}}
POLICY = {"g": ("minor", "1.0", "1.1"), "i": ("major", "1.0", "2.0")}
AGE = {"h": (1, 3), "i": (0, 7)}


def _u(key):
    host, _, name = key.rpartition("/")
    return {"name": name, "image": f"img/{name}:1",
            "host": host or "local"}


MIX = [_u(k) for k in ("a", "b", "c", "d", "e", "f", "g", "h", "i",
                       "nas/j", "nas/a")]


class _Store:
    def __init__(self, host, ev, lists, windows):
        self.host, self.ev = host, ev
        self.lists, self.windows = lists, windows

    def get_autoupdate(self):
        self.ev.append(f"list {self.host}")
        return set(self.lists.get(self.host, ()))

    def get_update_windows(self):
        self.ev.append(f"windows {self.host}")
        return dict(self.windows.get(self.host, {}))


class _LabelChecker:
    def __init__(self, ev, labels):
        self.ev, self.labels = ev, labels

    def get_container_labels(self, name):
        self.ev.append(f"labels {name}")
        return {"name": name}

    def label_bool(self, labels, key):
        v = self.labels.get(labels["name"])
        if v == "raise":
            raise ValueError("label unreadable")
        return v


def pick_row(updates, *, all_auto=False, lock_free=True, labels=LABELS,
             lists=LISTS, windows=WINDOWS, policy=POLICY, age=AGE,
             no_checker=False, multi=True):
    """Drive the real `handle_autoupdates` on a stand-in bot and return
    its trace: every question it asked, in order, what it did and said,
    and what it left in the pending file."""
    ev = []
    tmp = tempfile.mkdtemp()
    pending = os.path.join(tmp, "pending.json")
    with open(pending, "w", encoding="utf-8") as f:
        json.dump([{"name": "other", "image": "x", "host": "pve"}]
                  + [dict(u) for u in updates], f)
    stores = {h: _Store(h, ev, lists, windows) for h in ("local", "nas")}
    reg = types.SimpleNamespace(
        is_multi=multi,
        get=lambda n: types.SimpleNamespace(store=stores.get(n)))
    bot = types.SimpleNamespace()
    bot.config = types.SimpleNamespace(auto_update_all=all_auto,
                                       pending_file=pending)
    bot.store = stores["local"]
    bot.hosts = reg
    bot.t = T

    def _claim(**_k):
        ev.append(f"claim {'ok' if lock_free else 'busy'}")
        return lock_free

    bot.engine = types.SimpleNamespace(
        claim_update=_claim,
        release_update=lambda after=None, **_k: ev.append("release"))
    bot._run_queued_selfupdate = lambda: None
    bot.send_message = lambda text, **k: ev.append(f"send {text}")

    def _announce(text, **k):
        extra = ",".join(sorted(k))
        ev.append(f"announce[{extra}] {text}")
        return None
    bot.announce = _announce
    bot._display_name = lambda u: f"`{u['name']}`"
    bot.notify_updates = lambda upd, **k: ev.append(
        "notify " + ",".join(f"{u['host']}/{u['name']}" for u in upd)
        + f" {sorted(k.items())}")

    def _policy(u, checker):
        ev.append(f"policy {u['host']}/{u['name']}")
        return policy.get(u["name"])

    def _age(u, checker):
        ev.append(f"age {u['host']}/{u['name']}")
        return age.get(u["name"])
    bot._policy_decision = _policy
    bot._age_decision = _age

    def _batch(batch, checker, *, auto, **_k):
        ev.append("batch " + ",".join(f"{u['host']}/{u['name']}"
                                      for u in batch) + f" auto={auto}")
        return ([f"✅ `{u['name']}`: OK" for u in batch], len(batch), [])
    bot._process_update_batch = _batch

    real_open = update_window.is_window_open

    def _open(w, now=None):
        ev.append(f"window {w}")
        return w != "closed"
    update_window.is_window_open = _open
    checker = None if no_checker else _LabelChecker(ev, labels)
    try:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            n = TelegramBot.handle_autoupdates(bot, [dict(u) for u in updates],
                                               checker)
    finally:
        update_window.is_window_open = real_open
    ev.append(f"returned {n}")
    for line in out.getvalue().splitlines():
        ev.append(f"log {line}")
    with open(pending, encoding="utf-8") as f:
        left = json.load(f)
    ev.append("pending " + ",".join(f"{e.get('host')}/{e['name']}"
                                    for e in left))
    return ev


PICK_ROWS = {
    "mix": lambda: pick_row(MIX),
    "mix, AUTO_UPDATE_ALL": lambda: pick_row(MIX, all_auto=True),
    "mix, lock busy": lambda: pick_row(MIX, lock_free=False),
    "mix, no checker": lambda: pick_row(MIX, no_checker=True),
    "mix, one host": lambda: pick_row([u for u in MIX
                                       if u["host"] == "local"],
                                      multi=False),
    "empty": lambda: pick_row([]),
    "only manual": lambda: pick_row([_u("e"), _u("nas/a")]),
    "every window closed": lambda: pick_row(
        MIX, windows={"local": {n: "closed" for n in "abcdefghi"},
                      "nas": {"j": "closed"}}),
    "duplicates": lambda: pick_row([_u("a"), _u("a"), _u("f"), _u("f"),
                                    _u("e"), _u("e")]),
    "policy and age only": lambda: pick_row([_u("g"), _u("h"), _u("i")]),
}


# ── the scheduled pass through the real loop ─────────────────────────
class _SyncOutbox:
    """The outbox, run on the spot: the trace stays in one order. Off
    the loop's thread is test_scheduler_offthread's business."""

    def post(self, fn, *args, key=None):
        fn(*args)

    def drain(self, timeout=None):
        return True


class _HostChecker:
    def __init__(self, name, ev, plan):
        self.name, self.ev, self.plan = name, ev, plan

    def check_all(self, **kw):
        self.ev.append(f"check {self.name}{' ' + str(sorted(kw)) if kw else ''}")
        step = self.plan.pop(0) if self.plan else []
        if isinstance(step, BaseException):
            raise step
        return [dict(u) for u in step]


class _PassBot:
    def __init__(self, ev, told, handle, selfupdate):
        self.ev, self.told = ev, told
        self.handle, self.selfupdate = list(handle), selfupdate
        self.t = T
        self.enabled = True
        self.notifier = None
        outer = self

        class _Seam:
            def tell(self, text, others=None):
                outer.told.append(f"tell {text}" + (
                    "" if others is None else f" | others {others}"))

            def announce(self, text, **k):
                outer.told.append(f"announce {text}")
        self.broadcast = _Seam()

    def send_message(self, text, **k):
        self.told.append(f"send {text} {sorted(k.items())}")

    def handle_autoupdates(self, updates, checker):
        self.ev.append("handle " + ",".join(u["name"] for u in updates)
                       + f" on {checker.name}")
        step = self.handle.pop(0) if self.handle else 0
        if isinstance(step, BaseException):
            raise step
        return step

    def check_selfupdate_auto(self, defer_check=False):
        self.ev.append(f"selfupdate defer={defer_check}")
        if isinstance(self.selfupdate, BaseException):
            raise self.selfupdate
        return self.selfupdate

    def cleanup_guarded(self, checker):
        self.ev.append(f"cleanup on {checker.name}")
        return True, "✅ cleaned 1 image"

    def auto_pass_begin(self):
        self.ev.append("pass begin")
        return "PASS"

    def auto_pass_end(self, p):
        self.ev.append(f"pass end {p}")


class _Engine:
    def __init__(self, ev):
        self.ev = ev

    def hold_drain(self):
        self.ev.append("hold")

    def let_drain_go(self):
        self.ev.append("let go")

    def sweep_queue(self, kick):
        self.ev.append("sweep")

    def kick_drain(self):
        pass


def _cfg(tmp, **kw):
    c = types.SimpleNamespace(
        cron_schedule="* * * * *", monitor_enabled=False,
        disk_check_interval_seconds=300, monitor_interval_seconds=60,
        maintenance_file=os.path.join(tmp, "maintenance.json"),
        deferred_check_file=os.path.join(tmp, "deferred.json"),
        auto_selfupdate=False, auto_cleanup=False, language="en")
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def _world(names, plans, handle=(), selfupdate=False, registry=True,
           maintenance=False, **cfg):
    """A scheduler over `names` (local first), each host's `check_all`
    answering from `plans[name]` pass after pass; `maintenance` writes a
    maintenance file that lasts."""
    ev, told = [], []
    tmp = tempfile.mkdtemp()
    if maintenance:
        with open(os.path.join(tmp, "maintenance.json"), "w",
                  encoding="utf-8") as f:
            f.write('{"until": "forever"}')
    chk = {n: _HostChecker(n, ev, list(plans.get(n, ()))) for n in names}
    reg = None
    if registry:
        reg = hosts.HostRegistry([
            hosts.ManagedHost(n, None, chk[n], None,
                              endpoint="" if n == "local" else f"ssh://{n}",
                              is_local=(n == "local"))
            for n in names])
    bot = _PassBot(ev, told, handle, selfupdate)
    s = scheduler.Scheduler(_cfg(tmp, **cfg), chk[names[0]], bot,
                            hosts=reg, engine=_Engine(ev))
    s._outbox = _SyncOutbox()
    s._heartbeat = None
    s._check_disk_space = lambda: None
    return types.SimpleNamespace(s=s, ev=ev, told=told, tmp=tmp)


_BASE = datetime(2026, 11, 20, 3, 0, 0)
#: How long a row waits for the pass's worker thread.
LIMIT = 10


def _pass_first(w):
    """Since beta.4 the cron minute's pass runs on a worker thread and
    the loop's round goes on beside it. GOLDEN is the pass with the loop
    waiting for it, as on 467d45d, so here the loop waits for the worker
    right after starting it: the same pass on its own thread, and the
    round's rest after it. A worker that is not over in LIMIT seconds is
    a line in the trace."""
    s = w.s
    real_tick = s._tick

    def tick(minute):
        got = real_tick(minute)
        worker = getattr(s, "_worker", None)
        if worker is not None:
            worker.join(LIMIT)
            if worker.is_alive():
                w.ev.append("the pass did not end")
        return got
    s._tick = tick


def _norm(line):
    """Seconds left in a cooldown depend on how long the run took."""
    return re.sub(r"\b\d+(\s?)(s|seconds)\b", r"N\1\2", line)


def run_pass(w, passes=1):
    """`_run` for `passes` rounds of its 30 s sleep (a cron of every
    minute makes rounds 1, 3, 5 … cron minutes) and its trace."""
    clk = {"t": 1000.0, "n": 0}
    s = w.s

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return _BASE + timedelta(seconds=clk["t"] - 1000.0)

    def fake_sleep(sec):
        w.ev.append(f"sleep {sec}")
        clk["t"] += sec
        clk["n"] += 1
        if clk["n"] >= passes:
            s.running = False

    _pass_first(w)
    saved = (scheduler.time, weekly_report.maybe_send_weekly_report,
             notify_retry.flush, scheduler.datetime)
    scheduler.datetime = _Clock
    scheduler.time = types.SimpleNamespace(
        monotonic=lambda: clk["t"], sleep=fake_sleep, time=lambda: clk["t"])
    weekly_report.maybe_send_weekly_report = lambda *a, **k: False
    notify_retry.flush = lambda *a, **k: (0, 0)
    s.running = True
    crashed = None
    try:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            s._run()
    except Exception as e:                       # noqa: BLE001
        crashed = e
    finally:
        (scheduler.time, weekly_report.maybe_send_weekly_report,
         notify_retry.flush, scheduler.datetime) = saved
    return _trace(w, out.getvalue(), crashed)


def _trace(w, log, crashed):
    lines = list(w.ev)
    lines += [_norm(f"told {t}") for t in w.told]
    lines += [_norm(f"log {x}") for x in log.splitlines()]
    for name in ("nas", "pve"):
        left, why = hosts.unreachable_for(name)
        if left > 0:
            lines.append(_norm(f"memory {name}: {why}"))
    if crashed is not None:
        lines.append(f"crashed {type(crashed).__name__}: {crashed}")
    return lines


def _timeout():
    return subprocess.TimeoutExpired(["docker", "-H", "ssh://nas", "ps"], 30)


def _pass_row(names, plans, passes=1, **kw):
    def run():
        hosts.forget_unreachable()
        try:
            return run_pass(_world(names, plans, **kw), passes)
        finally:
            hosts.forget_unreachable()
    return run


def _resumed_row(names, plans, **kw):
    """The pass `_resume_deferred_check` starts after a self-update, on
    the spot instead of on a thread three seconds later."""
    def run():
        hosts.forget_unreachable()
        w = _world(names, plans, **kw)
        with open(w.s.config.deferred_check_file, "w", encoding="utf-8") as f:
            json.dump({"trigger_time": datetime.now().isoformat()}, f)

        class _Now:
            def __init__(self, target=None, daemon=None):
                self.target = target

            def start(self):
                self.target()
        saved = (scheduler.threading, scheduler.time)
        scheduler.threading = types.SimpleNamespace(Thread=_Now)
        scheduler.time = types.SimpleNamespace(
            sleep=lambda sec: w.ev.append(f"sleep {sec}"))
        crashed = None
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                w.s._resume_deferred_check()
        except Exception as e:                   # noqa: BLE001
            crashed = e
        finally:
            scheduler.threading, scheduler.time = saved
        from version import VERSION
        log = re.sub(r"marker age: [^)]*", "marker age: …", out.getvalue())
        w.told[:] = [t.replace(VERSION, "<version>") for t in w.told]
        try:
            return _trace(w, log, crashed)
        finally:
            hosts.forget_unreachable()
    return run


UPD = {"web": [{"name": "web", "image": "nginx:1", "host": "local"}],
       "two": [{"name": "web", "image": "nginx:1", "host": "local"},
               {"name": "db", "image": "pg:16", "host": "local"}],
       "nas": [{"name": "media", "image": "jf:10", "host": "nas"}],
       "pve": [{"name": "dns", "image": "pihole:5", "host": "pve"}]}

PASS_ROWS = {
    "one host, no registry, updates and cleanup": _pass_row(
        ["local"], {"local": [UPD["two"]]}, handle=[2], registry=False,
        auto_cleanup=True),
    "one host, registry, nothing to do": _pass_row(
        ["local"], {"local": [[]]}, auto_cleanup=True),
    "one host, the daemon raises": _pass_row(
        ["local"], {"local": [RuntimeError("daemon said no")]}),
    "one host, it times out": _pass_row(
        ["local"], {"local": [_timeout()]}),
    "three hosts over two cron minutes": _pass_row(
        ["local", "nas", "pve"],
        {"local": [UPD["web"], []],
         "nas": [_timeout(), UPD["nas"]],
         "pve": [UPD["pve"], UPD["pve"]]},
        passes=3, handle=[1, RuntimeError("batch broke"), 1],
        auto_cleanup=True),
    "three hosts, a broken daemon is asked again": _pass_row(
        ["local", "nas", "pve"],
        {"local": [[], []], "nas": [RuntimeError("no such image"), []],
         "pve": [[], []]},
        passes=3),
    "updates found, none applied: no cleanup": _pass_row(
        ["local", "nas"], {"local": [UPD["web"]], "nas": [UPD["nas"]]},
        handle=[0, None], auto_cleanup=True),
    "applied, cleanup off": _pass_row(
        ["local", "nas"], {"local": [UPD["web"]], "nas": [UPD["nas"]]},
        handle=[1, 1]),
    "maintenance": _pass_row(
        ["local", "nas"], {"local": [UPD["web"]]}, passes=2,
        maintenance=True),
    "self-update applied": _pass_row(
        ["local", "nas"], {"local": [UPD["web"]]}, selfupdate=True,
        auto_selfupdate=True),
    "self-update raises, the pass goes on": _pass_row(
        ["local", "nas"], {"local": [UPD["web"]], "nas": [[]]},
        handle=[1], selfupdate=RuntimeError("registry down"),
        auto_selfupdate=True, auto_cleanup=True),
    "self-update not applied": _pass_row(
        ["local"], {"local": [[]]}, selfupdate=False, auto_selfupdate=True),
    "resumed after a self-update, three hosts": _resumed_row(
        ["local", "nas", "pve"],
        {"local": [UPD["web"]], "nas": [_timeout()],
         "pve": [RuntimeError("no such image")]},
        handle=[1]),
    "resumed, a batch raises": _resumed_row(
        ["local", "nas"], {"local": [UPD["web"]], "nas": [UPD["nas"]]},
        handle=[RuntimeError("batch broke"), 1]),
    "resumed, one host": _resumed_row(
        ["local"], {"local": [UPD["two"]]}, handle=[2], registry=False),
}


def collect():
    out = {}
    for name, fn in PICK_ROWS.items():
        out[f"pick: {name}"] = fn()
    for name, fn in PASS_ROWS.items():
        out[f"pass: {name}"] = fn()
    return out


def snapshot():
    got = collect()
    print("GOLDEN = {")
    for k, v in got.items():
        print(f"    {k!r}: [")
        for line in v:
            print(f"        {line!r},")
        print("    ],")
    print("}")
    return 0


# ── GOLDEN: generated by --snapshot on 467d45d ───────────────────────
GOLDEN = {
    'pick: mix': [
        'labels a',
        'list local',
        'windows local',
        'labels b',
        'labels c',
        'labels d',
        'labels e',
        'labels f',
        'labels g',
        'labels h',
        'labels i',
        'labels j',
        'list nas',
        'windows nas',
        'labels a',
        'window open',
        'window None',
        'window None',
        'window closed',
        'window None',
        'window None',
        'window None',
        'window None',
        'policy local/a',
        'age local/a',
        'policy local/b',
        'age local/b',
        'policy local/d',
        'age local/d',
        'policy local/g',
        'policy local/h',
        'age local/h',
        'policy local/i',
        'policy nas/j',
        'age nas/j',
        'claim ok',
        'announce[] ⚡ Auto-updating 4 container(s): `a`, `b`, `d`, `j`',
        'batch local/a,local/b,local/d,nas/j auto=True',
        'announce[detail] ⚡ Auto-update complete: 4 updated',
        'release',
        'announce[] ⏰ Outside maintenance window — auto-update skipped for: `f`',
        'announce[] ⏸ `g`: held back by update policy (minor 1.0 → 1.1). Run /update g to apply, or set docksentry.policy=all.',
        'announce[] ⏸ `i`: held back by update policy (major 1.0 → 2.0). Run /update i to apply, or set docksentry.policy=all.',
        'announce[] ⏳ *h*: update held back — the new image is 1 day(s) old, and this container waits 3. It will be applied automatically in about 2 day(s). Use /update to apply it now.',
        "notify local/c,local/e,nas/a,local/g,local/i,local/h [('auto', True)]",
        'returned 4',
        'pending pve/other,local/c,local/e,local/f,local/g,local/h,local/i,nas/a',
    ],
    'pick: mix, AUTO_UPDATE_ALL': [
        'labels a',
        'labels b',
        'labels c',
        'labels d',
        'labels e',
        'labels f',
        'labels g',
        'labels h',
        'labels i',
        'labels j',
        'labels a',
        'list local',
        'windows local',
        'window open',
        'window None',
        'window None',
        'window None',
        'window closed',
        'window None',
        'window None',
        'window None',
        'list nas',
        'windows nas',
        'window None',
        'window None',
        'policy local/a',
        'age local/a',
        'policy local/b',
        'age local/b',
        'policy local/d',
        'age local/d',
        'policy local/e',
        'age local/e',
        'policy local/g',
        'policy local/h',
        'age local/h',
        'policy local/i',
        'policy nas/j',
        'age nas/j',
        'policy nas/a',
        'age nas/a',
        'claim ok',
        'announce[] ⚡ Auto-updating 6 container(s): `a`, `b`, `d`, `e`, `j`, `a`',
        'batch local/a,local/b,local/d,local/e,nas/j,nas/a auto=True',
        'announce[detail] ⚡ Auto-update complete: 6 updated',
        'release',
        'announce[] ⏰ Outside maintenance window — auto-update skipped for: `f`',
        'announce[] ⏸ `g`: held back by update policy (minor 1.0 → 1.1). Run /update g to apply, or set docksentry.policy=all.',
        'announce[] ⏸ `i`: held back by update policy (major 1.0 → 2.0). Run /update i to apply, or set docksentry.policy=all.',
        'announce[] ⏳ *h*: update held back — the new image is 1 day(s) old, and this container waits 3. It will be applied automatically in about 2 day(s). Use /update to apply it now.',
        "notify local/c,local/g,local/i,local/h [('auto', True)]",
        'returned 6',
        'pending pve/other,local/c,local/f,local/g,local/h,local/i',
    ],
    'pick: mix, lock busy': [
        'labels a',
        'list local',
        'windows local',
        'labels b',
        'labels c',
        'labels d',
        'labels e',
        'labels f',
        'labels g',
        'labels h',
        'labels i',
        'labels j',
        'list nas',
        'windows nas',
        'labels a',
        'window open',
        'window None',
        'window None',
        'window closed',
        'window None',
        'window None',
        'window None',
        'window None',
        'policy local/a',
        'age local/a',
        'policy local/b',
        'age local/b',
        'policy local/d',
        'age local/d',
        'policy local/g',
        'policy local/h',
        'age local/h',
        'policy local/i',
        'policy nas/j',
        'age nas/j',
        'claim busy',
        'announce[] ⏰ Outside maintenance window — auto-update skipped for: `f`',
        'announce[] ⏸ `g`: held back by update policy (minor 1.0 → 1.1). Run /update g to apply, or set docksentry.policy=all.',
        'announce[] ⏸ `i`: held back by update policy (major 1.0 → 2.0). Run /update i to apply, or set docksentry.policy=all.',
        'announce[] ⏳ *h*: update held back — the new image is 1 day(s) old, and this container waits 3. It will be applied automatically in about 2 day(s). Use /update to apply it now.',
        "notify local/c,local/e,nas/a,local/g,local/i,local/h [('auto', True)]",
        'returned 0',
        'log Auto-update skipped: another update flow is running (will retry next tick)',
        'pending pve/other,local/a,local/b,local/c,local/d,local/e,local/f,local/g,local/h,local/i,nas/j,nas/a',
    ],
    'pick: mix, no checker': [
        'list local',
        'windows local',
        'list nas',
        'windows nas',
        'window open',
        'window None',
        'window None',
        'window closed',
        'window None',
        'window None',
        'window None',
        'window None',
        'policy local/a',
        'age local/a',
        'policy local/c',
        'age local/c',
        'policy local/d',
        'age local/d',
        'policy local/g',
        'policy local/h',
        'age local/h',
        'policy local/i',
        'policy nas/j',
        'age nas/j',
        'claim ok',
        'announce[] ⚡ Auto-updating 4 container(s): `a`, `c`, `d`, `j`',
        'batch local/a,local/c,local/d,nas/j auto=True',
        'announce[detail] ⚡ Auto-update complete: 4 updated',
        'release',
        'announce[] ⏰ Outside maintenance window — auto-update skipped for: `f`',
        'announce[] ⏸ `g`: held back by update policy (minor 1.0 → 1.1). Run /update g to apply, or set docksentry.policy=all.',
        'announce[] ⏸ `i`: held back by update policy (major 1.0 → 2.0). Run /update i to apply, or set docksentry.policy=all.',
        'announce[] ⏳ *h*: update held back — the new image is 1 day(s) old, and this container waits 3. It will be applied automatically in about 2 day(s). Use /update to apply it now.',
        "notify local/b,local/e,nas/a,local/g,local/i,local/h [('auto', True)]",
        'returned 4',
        'pending pve/other,local/b,local/e,local/f,local/g,local/h,local/i,nas/a',
    ],
    'pick: mix, one host': [
        'labels a',
        'list local',
        'windows local',
        'labels b',
        'labels c',
        'labels d',
        'labels e',
        'labels f',
        'labels g',
        'labels h',
        'labels i',
        'window open',
        'window None',
        'window None',
        'window closed',
        'window None',
        'window None',
        'window None',
        'policy local/a',
        'age local/a',
        'policy local/b',
        'age local/b',
        'policy local/d',
        'age local/d',
        'policy local/g',
        'policy local/h',
        'age local/h',
        'policy local/i',
        'claim ok',
        'announce[] ⚡ Auto-updating 3 container(s): `a`, `b`, `d`',
        'batch local/a,local/b,local/d auto=True',
        'announce[detail] ⚡ Auto-update complete: 3 updated',
        'release',
        'announce[] ⏰ Outside maintenance window — auto-update skipped for: `f`',
        'announce[] ⏸ `g`: held back by update policy (minor 1.0 → 1.1). Run /update g to apply, or set docksentry.policy=all.',
        'announce[] ⏸ `i`: held back by update policy (major 1.0 → 2.0). Run /update i to apply, or set docksentry.policy=all.',
        'announce[] ⏳ *h*: update held back — the new image is 1 day(s) old, and this container waits 3. It will be applied automatically in about 2 day(s). Use /update to apply it now.',
        "notify local/c,local/e,local/g,local/i,local/h [('auto', True)]",
        'returned 3',
        'pending pve/other,local/c,local/e,local/f,local/g,local/h,local/i',
    ],
    'pick: empty': [
        'returned 0',
        'pending pve/other',
    ],
    'pick: only manual': [
        'labels e',
        'list local',
        'windows local',
        'labels a',
        'list nas',
        'windows nas',
        "notify local/e,nas/a [('auto', True)]",
        'returned 0',
        'pending pve/other,local/e,nas/a',
    ],
    'pick: every window closed': [
        'labels a',
        'list local',
        'windows local',
        'labels b',
        'labels c',
        'labels d',
        'labels e',
        'labels f',
        'labels g',
        'labels h',
        'labels i',
        'labels j',
        'list nas',
        'windows nas',
        'labels a',
        'window closed',
        'window closed',
        'window closed',
        'window closed',
        'window closed',
        'window closed',
        'window closed',
        'window closed',
        'announce[] ⏰ Outside maintenance window — auto-update skipped for: `a`, `b`, `d`, `f`, `g`, `h`, `i`, `j`',
        "notify local/c,local/e,nas/a [('auto', True)]",
        'returned 0',
        'pending pve/other,local/a,local/b,local/c,local/d,local/e,local/f,local/g,local/h,local/i,nas/j,nas/a',
    ],
    'pick: duplicates': [
        'labels a',
        'list local',
        'windows local',
        'labels a',
        'labels f',
        'labels f',
        'labels e',
        'labels e',
        'window open',
        'window open',
        'window closed',
        'window closed',
        'policy local/a',
        'age local/a',
        'policy local/a',
        'age local/a',
        'claim ok',
        'announce[] ⚡ Auto-updating 2 container(s): `a`, `a`',
        'batch local/a,local/a auto=True',
        'announce[detail,others] ⚡ Auto-update complete · `local`: 2 updated',
        'release',
        'announce[] ⏰ Outside maintenance window — auto-update skipped for: `f`, `f`',
        "notify local/e,local/e [('auto', True)]",
        'returned 2',
        'pending pve/other,local/f,local/f,local/e,local/e',
    ],
    'pick: policy and age only': [
        'labels g',
        'list local',
        'windows local',
        'labels h',
        'labels i',
        'window None',
        'window None',
        'window None',
        'policy local/g',
        'policy local/h',
        'age local/h',
        'policy local/i',
        'announce[] ⏸ `g`: held back by update policy (minor 1.0 → 1.1). Run /update g to apply, or set docksentry.policy=all.',
        'announce[] ⏸ `i`: held back by update policy (major 1.0 → 2.0). Run /update i to apply, or set docksentry.policy=all.',
        'announce[] ⏳ *h*: update held back — the new image is 1 day(s) old, and this container waits 3. It will be applied automatically in about 2 day(s). Use /update to apply it now.',
        "notify local/g,local/i,local/h [('auto', True)]",
        'returned 0',
        'pending pve/other,local/g,local/h,local/i',
    ],
    'pass: one host, no registry, updates and cleanup': [
        'hold',
        'check local',
        'handle web,db on local',
        'cleanup on local',
        'let go',
        'sweep',
        'sleep 30',
        "told send ✅ cleaned 1 image [('auto', True)]",
        'log Scheduler started with schedule: * * * * *',
        'log Scheduled check triggered at 2026-11-20 03:00',
        'log Auto cleanup: ✅ cleaned 1 image',
    ],
    'pass: one host, registry, nothing to do': [
        'hold',
        'check local',
        'let go',
        'sweep',
        'sleep 30',
        'log Scheduler started with schedule: * * * * *',
        'log Scheduled check triggered at 2026-11-20 03:00',
    ],
    'pass: one host, the daemon raises': [
        'hold',
        'check local',
        'let go',
        'sweep',
        'sleep 30',
        'told tell ⚠️ Host `local` could not be checked: daemon said no',
        'log Scheduler started with schedule: * * * * *',
        'log Scheduled check triggered at 2026-11-20 03:00',
        'log Scheduled check error: daemon said no',
    ],
    'pass: one host, it times out': [
        'hold',
        'check local',
        'let go',
        'sweep',
        'sleep 30',
        'told tell ⚠️ `local` unreachable (Docker is not answering) | others ⚠️ Host `local` could not be checked: no answer within N seconds',
        'log Scheduler started with schedule: * * * * *',
        'log Scheduled check triggered at 2026-11-20 03:00',
        "log Scheduled check error: Command '['docker', '-H', 'ssh://nas', 'ps']' timed out after N seconds",
    ],
    'pass: three hosts over two cron minutes': [
        'hold',
        'pass begin',
        'check local',
        'handle web on local',
        'check nas',
        'check pve',
        'handle dns on pve',
        'pass end PASS',
        'cleanup on local',
        'let go',
        'sweep',
        'sleep 30',
        'sweep',
        'sleep 30',
        'hold',
        'pass begin',
        'check local',
        # Changed on purpose in F1: the second pass asks nas although
        # the first one found it dead a minute ago (A86). It answers, so
        # its update runs and it is reported back; until F1 it was
        # skipped, logged again and left in the memory.
        'check nas',
        'handle media on nas',
        'check pve',
        'handle dns on pve',
        'pass end PASS',
        'cleanup on local',
        'let go',
        'sweep',
        'sleep 30',
        'told tell ⚠️ `nas` unreachable (Docker is not answering) | others ⚠️ Host `nas` could not be checked: no answer within N seconds',
        'told tell ⚠️ Host `pve` could not be checked: batch broke',
        "told send ✅ cleaned 1 image [('auto', True)]",
        'told tell ✅ Host `nas` is reachable again — it is back in the scheduled check.',
        'told tell ✅ Host `pve` is reachable again — it is back in the scheduled check.',
        "told send ✅ cleaned 1 image [('auto', True)]",
        'log Scheduler started with schedule: * * * * *',
        'log Scheduled check triggered at 2026-11-20 03:00',
        "log Scheduled check error on nas: Command '['docker', '-H', 'ssh://nas', 'ps']' timed out after N seconds",
        'log Scheduled check error on pve: batch broke',
        'log Auto cleanup: ✅ cleaned 1 image',
        'log Scheduled check triggered at 2026-11-20 03:01',
        'log Auto cleanup: ✅ cleaned 1 image',
    ],
    'pass: three hosts, a broken daemon is asked again': [
        'hold',
        'pass begin',
        'check local',
        'check nas',
        'check pve',
        'pass end PASS',
        'let go',
        'sweep',
        'sleep 30',
        'sweep',
        'sleep 30',
        'hold',
        'pass begin',
        'check local',
        'check nas',
        'check pve',
        'pass end PASS',
        'let go',
        'sweep',
        'sleep 30',
        'told tell ⚠️ Host `nas` could not be checked: no such image',
        'told tell ✅ Host `nas` is reachable again — it is back in the scheduled check.',
        'log Scheduler started with schedule: * * * * *',
        'log Scheduled check triggered at 2026-11-20 03:00',
        'log Scheduled check error on nas: no such image',
        'log Scheduled check triggered at 2026-11-20 03:01',
    ],
    'pass: updates found, none applied: no cleanup': [
        'hold',
        'pass begin',
        'check local',
        'handle web on local',
        'check nas',
        'handle media on nas',
        'pass end PASS',
        'let go',
        'sweep',
        'sleep 30',
        'log Scheduler started with schedule: * * * * *',
        'log Scheduled check triggered at 2026-11-20 03:00',
    ],
    'pass: applied, cleanup off': [
        'hold',
        'pass begin',
        'check local',
        'handle web on local',
        'check nas',
        'handle media on nas',
        'pass end PASS',
        'let go',
        'sweep',
        'sleep 30',
        'log Scheduler started with schedule: * * * * *',
        'log Scheduled check triggered at 2026-11-20 03:00',
    ],
    'pass: maintenance': [
        'sleep 30',
        'sweep',
        'sleep 30',
        'log Scheduler started with schedule: * * * * *',
        'log Scheduled check at 2026-11-20 03:00 skipped — maintenance mode active',
    ],
    'pass: self-update applied': [
        'hold',
        'selfupdate defer=True',
        'let go',
        'log Scheduler started with schedule: * * * * *',
        'log Scheduled check triggered at 2026-11-20 03:00',
        'log Self-update applied, exiting tick — check will resume after restart',
    ],
    'pass: self-update raises, the pass goes on': [
        'hold',
        'selfupdate defer=True',
        'pass begin',
        'check local',
        'handle web on local',
        'check nas',
        'pass end PASS',
        'cleanup on local',
        'let go',
        'sweep',
        'sleep 30',
        "told send ✅ cleaned 1 image [('auto', True)]",
        'log Scheduler started with schedule: * * * * *',
        'log Scheduled check triggered at 2026-11-20 03:00',
        'log Auto selfupdate error: registry down',
        'log Auto cleanup: ✅ cleaned 1 image',
    ],
    'pass: self-update not applied': [
        'hold',
        'selfupdate defer=True',
        'check local',
        'let go',
        'sweep',
        'sleep 30',
        'log Scheduler started with schedule: * * * * *',
        'log Scheduled check triggered at 2026-11-20 03:00',
    ],
    'pass: resumed after a self-update, three hosts': [
        'sleep 3',
        'hold',
        'pass begin',
        'check local',
        'handle web on local',
        'check nas',
        'check pve',
        'pass end PASS',
        'let go',
        'told announce ✅ Restarted on v<version> — checking your containers...',
        'log Resuming deferred check after self-update (marker age: …)',
        "log Deferred check error on nas: Command '['docker', '-H', 'ssh://nas', 'ps']' timed out after N seconds",
        'log Deferred check error on pve: no such image',
    ],
    'pass: resumed, a batch raises': [
        'sleep 3',
        'hold',
        'pass begin',
        'check local',
        'handle web on local',
        'check nas',
        'handle media on nas',
        'pass end PASS',
        'let go',
        'told announce ✅ Restarted on v<version> — checking your containers...',
        'log Resuming deferred check after self-update (marker age: …)',
        'log Deferred check error on local: batch broke',
    ],
    'pass: resumed, one host': [
        'sleep 3',
        'hold',
        'check local',
        'handle web,db on local',
        'let go',
        'told announce ✅ Restarted on v<version> — checking your containers...',
        'log Resuming deferred check after self-update (marker age: …)',
    ],
}
# ── end GOLDEN ───────────────────────────────────────────────────────


def golden():
    got = collect()
    for k, want in GOLDEN.items():
        have = got.get(k)
        check(f"as before: {k}", have == want,
              "" if have is None else "\n" + "\n".join(
                  f"        {'=' if a == b else '≠'} {a!r} | was {b!r}"
                  for a, b in zip(have + [None] * (len(want) - len(have)),
                                  want + [None] * (len(have) - len(want)))))
    check("every row of the matrix has its golden answer",
          GOLDEN and set(got) == set(GOLDEN),
          f"no golden for {sorted(set(got) - set(GOLDEN))}, "
          f"golden without a row {sorted(set(GOLDEN) - set(got))}")


# ── the core: auto_select.select with hand values ────────────────────
def _first(ev, prefix):
    return next((i for i, x in enumerate(ev) if x.startswith(prefix)), -1)


def _last(ev, prefix):
    return max((i for i, x in enumerate(ev) if x.startswith(prefix)),
               default=10 ** 6)


def core_select():
    import auto_select
    ev = []
    stores = {h: _Store(h, ev, LISTS, WINDOWS) for h in ("local", "nas")}
    real_open = update_window.is_window_open

    def _open(w, now=None):
        ev.append(f"window {w}")
        return w != "closed"
    update_window.is_window_open = _open
    try:
        pick = auto_select.select(
            [dict(u) for u in MIX], checker=_LabelChecker(ev, LABELS),
            store_for=lambda h: stores[h], host_of=lambda u: u["host"],
            all_auto=False,
            policy_of=lambda u: (ev.append(f"policy {u['name']}")
                                 or POLICY.get(u["name"])),
            age_of=lambda u: (ev.append(f"age {u['name']}")
                              or AGE.get(u["name"])))
    finally:
        update_window.is_window_open = real_open

    def names(xs):
        return [f"{u['host']}/{u['name']}" if isinstance(u, dict)
                else f"{u[0]['host']}/{u[0]['name']}" for u in xs]
    check("select: the label wins, then the host's list (b in, c out, "
          "d by its list)",
          names(pick.candidates) == ["local/a", "local/b", "local/d",
                                     "local/f", "local/g", "local/h",
                                     "local/i", "nas/j"],
          f"{names(pick.candidates)}")
    check("select: a closed window holds its candidate",
          names(pick.window_closed) == ["local/f"],
          f"{names(pick.window_closed)}")
    check("select: the policy is asked first, the age after it",
          [tuple(x[1:]) for x in pick.policy_held]
          == [("minor", "1.0", "1.1"), ("major", "1.0", "2.0")]
          and [tuple(x[1:]) for x in pick.age_held] == [(1, 3)],
          f"policy {pick.policy_held}, age {pick.age_held}")
    check("select: what is left goes in",
          names(pick.apply) == ["local/a", "local/b", "local/d", "nas/j"],
          f"{names(pick.apply)}")
    check("select: every update that is not a candidate is manual",
          names(pick.manual) == ["local/c", "local/e", "nas/a"],
          f"{names(pick.manual)}")
    check("select: each host's store is read once",
          ev.count("list local") == 1 and ev.count("windows local") == 1
          and ev.count("list nas") == 1 and ev.count("windows nas") == 1,
          f"{ev}")
    check("select: labels for every update first, windows next, then "
          "policy and age per container",
          _last(ev, "labels ") < _first(ev, "window ")
          and _last(ev, "window ") < _first(ev, "policy ")
          and ev.index("policy a") < ev.index("age a")
          < ev.index("policy b"),
          f"{ev}")

    # AUTO_UPDATE_ALL never reads the list for a container it decides.
    ev.clear()
    pick = auto_select.select(
        [_u("e")], checker=None, store_for=lambda h: stores[h],
        host_of=lambda u: u["host"], all_auto=True,
        policy_of=lambda u: None, age_of=lambda u: None)
    check("select: AUTO_UPDATE_ALL takes every update without a label, "
          "and asks the store only for its window",
          names(pick.apply) == ["local/e"]
          and ev == ["list local", "windows local"], f"{ev}")


# ── the loop: _tick and _walk_hosts on their own ─────────────────────
def _tick_to_end(w, minute):
    """`_tick(minute)` and then the pass it started, on its worker
    thread, to its end. Returns what `_tick` answered and whether the
    pass was over within LIMIT."""
    got = w.s._tick(minute)
    worker = getattr(w.s, "_worker", None)
    if worker is None:
        return got, None
    worker.join(LIMIT)
    return got, not worker.is_alive()


def core_tick():
    hosts.forget_unreachable()
    w = _world(["local", "nas"], {"local": [UPD["web"]], "nas": [[]]},
               handle=[1], auto_cleanup=True)
    with contextlib.redirect_stdout(io.StringIO()):
        got, over = _tick_to_end(w, "2026-11-20 03:00")
    check("_tick: a pass it started says so, and the pass runs to its end "
          "on its worker",
          got == scheduler.TICK_STARTED and over is True
          and w.s._restarting is False and w.s._pass.running() is None,
          f"{got!r}, over {over}")
    check("…holding the queue, the pass, both hosts, the cleanup, and the "
          "hold let go at its end",
          w.ev == ["hold", "pass begin", "check local", "handle web on local",
                   "check nas", "pass end PASS", "cleanup on local",
                   "let go"],
          f"{w.ev}")

    w = _world(["local"], {"local": [UPD["web"]]}, maintenance=True)
    with contextlib.redirect_stdout(io.StringIO()):
        got, over = _tick_to_end(w, "2026-11-20 03:00")
    check("_tick: maintenance says so, starts no pass and touches nothing",
          got == scheduler.TICK_MAINTENANCE and over is None and w.ev == [],
          f"{got!r}, worker over {over}, {w.ev}")

    w = _world(["local"], {"local": [UPD["web"]]}, selfupdate=True,
               auto_selfupdate=True)
    with contextlib.redirect_stdout(io.StringIO()):
        got, over = _tick_to_end(w, "2026-11-20 03:00")
    check("_tick: a pass that applied a self-update tells the loop the "
          "process is going",
          got == scheduler.TICK_STARTED and over is True
          and w.s._restarting is True
          and w.ev == ["hold", "selfupdate defer=True", "let go"],
          f"{got!r}, over {over}, restarting {w.s._restarting}, {w.ev}")

    w = _world(["local", "nas"], {"local": [_timeout()], "nas": [[]]})
    with contextlib.redirect_stdout(io.StringIO()):
        n = w.s._walk_hosts(lambda c, _n: c.check_all(), what="Probe",
                            scheduled=False)
    check("_walk_hosts unscheduled: logs, tells nobody, counts nothing",
          n == 0 and w.told == [], f"{n} {w.told}")
    hosts.forget_unreachable()

    # A cleanup that raises is logged, and the loop goes on: the next
    # cron minute runs its pass.
    w = _world(["local"], {"local": [UPD["web"], UPD["web"]]},
               handle=[1, 1], auto_cleanup=True)

    def _boom():
        w.ev.append("cleanup raised")
        raise RuntimeError("prune failed")
    w.s._auto_cleanup = _boom
    trace = run_pass(w, passes=3)
    check("_tick: a cleanup that raises is logged, the next pass still runs",
          trace.count("cleanup raised") == 2
          and "log Auto cleanup error: prune failed" in trace
          and not any(x.startswith("crashed") for x in trace), f"{trace}")

    # Something that escapes the host walk still closes the pass's
    # status message. It ends the pass on its worker, where it is logged
    # with the minute, in the words the loop had for it; the guard and
    # the hold are let go.
    w = _world(["local", "nas"], {"local": [_timeout()], "nas": [[]]})

    def _fails(*_a, **_k):
        raise RuntimeError("could not say it")
    w.s._host_failed = _fails
    with contextlib.redirect_stdout(io.StringIO()) as out:
        got, over = _tick_to_end(w, "2026-11-20 03:00")
    check("_tick: a pass that raises in its walk still closes its status",
          got == scheduler.TICK_STARTED and over is True
          and w.ev[-2:] == ["pass end PASS", "let go"], f"{got!r} {w.ev}")
    check("…is logged with its minute and the reason, and leaves the "
          "next pass free to run",
          "Scheduled check at 2026-11-20 03:00 failed: could not say it"
          in out.getvalue() and w.s._pass.running() is None,
          f"{out.getvalue()!r}, guard {w.s._pass.running()!r}")
    hosts.forget_unreachable()


# ── HostRegistry.checkers asks targets_for ───────────────────────────
def core_checkers():
    import container_flags
    a = hosts.ManagedHost("local", None, "chk-local", None, is_local=True)
    b = hosts.ManagedHost("nas", None, "chk-nas", None,
                          endpoint="ssh://nas")
    one = hosts.HostRegistry([a])
    two = hosts.HostRegistry([a, b])
    check("checkers: one host is the local checker with no name",
          one.checkers() == [("chk-local", "")], f"{one.checkers()}")
    check("checkers: several hosts, each with its name, local first",
          two.checkers() == [("chk-local", "local"), ("chk-nas", "nas")],
          f"{two.checkers()}")
    seen = []
    real = container_flags.targets_for

    def spy(mode, registry, token, **kw):
        seen.append((mode, token))
        return [registry.get("nas")], None
    container_flags.targets_for = spy
    try:
        got = two.checkers()
    finally:
        container_flags.targets_for = real
    check("checkers: the hosts are targets_for's answer to a read with no "
          "host named",
          seen == [("read", None)] and got == [("chk-nas", "nas")],
          f"asked {seen}, got {got}")


# ── no private copy left behind ──────────────────────────────────────
def no_copies():
    tsrc = srcslice.method_source(TelegramBot, "handle_autoupdates",
                                  label="handle_autoupdates") or ""
    check("handle_autoupdates asks the core which updates go in",
          "auto_select.select(" in tsrc)
    check("…and keeps no gate of its own (labels, windows, store reads)",
          tsrc and not any(x in tsrc for x in (
              "is_window_open", "label_bool", "get_update_windows",
              "get_autoupdate", "_policy_decision(u, checker)\n")),
          "")
    src = open(os.path.join(APP, "scheduler.py"), encoding="utf-8").read()
    cls = next((n for n in ast.parse(src).body
                if isinstance(n, ast.ClassDef) and n.name == "Scheduler"),
               None)
    check("scheduler.py defines the Scheduler class", cls is not None)
    if cls is None:
        return
    fns = {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}

    def calls(name):
        """Methods that call `….name(…)` (docstrings do not count)."""
        return [m for m, fn in fns.items() if any(
            isinstance(x, ast.Call) and isinstance(x.func, ast.Attribute)
            and x.func.attr == name for x in ast.walk(fn))]
    def names(name):
        """Methods that mention `….name` at all, called or handed on."""
        return [m for m, fn in fns.items() if any(
            isinstance(x, ast.Attribute) and x.attr == name
            for x in ast.walk(fn))]
    check("the loop leaves the cron minute to _tick, and _tick hands the "
          "pass to its worker (_run_pass)",
          calls("_tick") == ["_run"] and names("_run_pass") == ["_tick"]
          and calls("_run_pass") == []
          and calls("check_selfupdate_auto") == ["_run_pass"],
          f"_tick from {calls('_tick')}, _run_pass named in "
          f"{names('_run_pass')} and called in {calls('_run_pass')}, "
          f"self-update from {calls('check_selfupdate_auto')}")
    # `_try_again` is the walk's own second try for a batch that found
    # the lock held; nobody but the walk calls it.
    check("both passes walk the hosts through _walk_hosts, and only it "
          "hands updates on",
          sorted(calls("_walk_hosts")) == ["_resume_deferred_check",
                                           "_run_pass"]
          and sorted(calls("handle_autoupdates")) == ["_try_again",
                                                      "_walk_hosts"]
          and calls("_try_again") == ["_walk_hosts"],
          f"walk from {calls('_walk_hosts')}, handed on from "
          f"{calls('handle_autoupdates')}, second try from "
          f"{calls('_try_again')}")


def main():
    if "--snapshot" in sys.argv:
        return snapshot()
    _try("golden", golden)
    _try("auto_select.select", core_select)
    _try("_tick / _walk_hosts", core_tick)
    _try("HostRegistry.checkers", core_checkers)
    _try("no copies", no_copies)
    bad = [k for k, v in checks.items() if not v]
    for k, v in checks.items():
        print(f"  {'✅' if v else '❌'} {k}")
    print(f"{len(checks) - len(bad)}/{len(checks)} passed")
    print("FAIL" if bad else "PASS")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
