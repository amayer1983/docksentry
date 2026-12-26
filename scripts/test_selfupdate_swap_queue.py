#!/usr/bin/env python3
"""The queue around a self-update, and the drain's words (Q16h).

Measured on f6824c8 with the three channels on one engine, as main.py
wires them (scratchpad xq/probes p1, p3, p5):

  * A self-update that swaps took the queue with it, unnamed. A tap
    held the lock, Discord and the Web UI queued `web @nas` and `db`
    behind it, `/selfupdate` queued too; when the tap ended, its release
    started the self-update inside `after`, the helper launched, and the
    process would have been stopped with both still on the queue. Nobody
    was told. The same behind a scheduled pass that held the drainer.
  * While the helper was swapping, a tap was still answered "queued —
    position 2", for a queue the restart was about to throw away.
  * `selfupdate.start` gives its lock back by hand, so a self-update
    that found nothing left whatever had queued meanwhile for the next
    sweep (the poll loop, or the scheduler's tick 30–60 s later).
  * An entry that was updated by the batch it waited behind came off
    the queue as a nameless "⚠️ No pending updates found." — twice, for
    two entries, under three green results.
  * The drain named containers without their host (`web` for nas's) and
    told a Discord channel to "tap them again".

And from the Q16g review (scratchpad q16grr/probe/p2.py): a Web major
confirmation of a pinned container answered only in Telegram, the page
said nothing; a held major in Telegram lost its Confirm/Skip buttons; a
tap on a container whose netns snapshot had just timed out on a dead
host still asked that host for its labels (10 s more).

The self-update runs for real here — `start`, `run`, `swap` — with the
daemon stood in for: every `docker` call answers from a script, and the
30-second wait for the helper's stop waits on an event instead. The
helper's launch is where each row looks: what had been said, and what
was on the queue, the moment the helper would have started.

Q16i, from the review of 2ddd2a0 (scratchpad q16hrr/probe h1–h4),
measured on 2ddd2a0:

  * The queue was named "did not run" and dropped BEFORE the helper
    started. A helper that then failed (rc≠0) or whose launch timed out
    left the queue gone for a swap that never happened; the timeout said
    nothing at all, only the log had it (h1).
  * A helper that started but never stopped this process left the swap
    flag up and the lock held after the 30-second wait: every later tap
    was refused "updating itself" for the life of the process (h2 a).
  * `claim_or_queue` read the flag before it queued; an entry that was
    past the check when the swap began went onto the queue after the
    drop (h2 b).
  * "was already updated" came for every entry whose pending row was
    gone — also for one the batch it waited behind had FAILED (h3).
  * The drain's unreadable-pin-list refusal named no container, once per
    entry (h4); `host_unknown` named only the host.

The follow-ups of Q16i are measured in `stop_edge_checks`, the third
review of them (the automatic self-update's corrections, a release during
a stop) in `auto_checks`.
"""

import re
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import test_telegram_dispatch_matrix as m  # noqa: E402
import test_telegram_callback_matrix as t3  # noqa: E402
import test_discord_dispatch_matrix as t4  # noqa: E402
import test_web_action_matrix as t5  # noqa: E402
import test_queue_held_back  # noqa: E402,F401  (its pin/label steps)

t4.ENV.update(t5.ENV)

import selfupdate as _selfupdate  # noqa: E402

#: The real body. The matrix harnesses stand `selfupdate.run` in for a
#: line in their event log once a row is built; here it has to run.
REAL_RUN = _selfupdate.run

# ── the sentences, written by hand before the change ───────────────────
DROP = ("⚠️ Docksentry is updating itself and restarts now, so these "
        "queued updates did not run: {}. They stay in the update list — "
        "start them again once it's back.")
REFUSED_SU = ("⏳ Docksentry is updating itself right now — nothing was "
              "queued. Try again once it's back.")
ALREADY = ("✅ `{}` was already updated while this one waited. Nothing "
           "left to do.")
PENDING_UNREADABLE = ("⚠️ `{}` did not run from the queue: the list of "
                      "pending updates can't be read. The next check "
                      "writes it again.")
NAMELESS = "⚠️ No pending updates found."
NOT_LISTED = "ℹ️ `{}` is no longer in the update list — nothing to do."
NOT_HAPPENED = ("❌ The self-update did not happen: the helper container "
                "did not start ({}). Docksentry keeps running the current "
                "version, and queued updates go on.")
#: A launch that times out is not known not to have started (follow-up of
#: Q16i): its own sentence, not "did not start".
NOT_CONFIRMED = ("⚠️ The self-update could not be confirmed: the helper "
                 "container's start did not answer within 30 seconds. "
                 "Docksentry keeps running the current version for now, and "
                 "updates can be started again. If the helper did start after "
                 "all, Docksentry restarts shortly.")
NOT_STOPPED = ("❌ The self-update did not happen: the helper started, but "
               "Docksentry was still running 30 seconds later. It keeps "
               "running the current version, and updates can be started "
               "again.")
PIN_LIST_SKIP = ("📌 `{}` did not run from the queue: the pin list "
                 "(`pinned_containers.json`) could not be read, so every "
                 "container counts as pinned. Repair or remove the file, then "
                 "start it again.")
REFUSED_PIN = "📌 No update was started: the pin list"
HOST_SKIP = ("❌ `{}` did not run from the queue: host `{}` is not managed "
             "here. Managed hosts: {}")
#: A self-update that did not happen because this process is being stopped
#: (review of 3999b85): no restart is claimed, and nothing "keeps running".
STOPPED_INSTEAD = ("❌ The self-update did not happen: Docksentry is being "
                   "stopped, and the helper container did not start. The "
                   "container stays on the current version.")
#: A self-update that `start` refuses because the stop has begun (fourth
#: review): no helper was ever involved, so none "did not start".
REFUSED_STOPPING = ("❌ The self-update did not start: Docksentry is being "
                    "stopped. Start it again once Docksentry is running "
                    "again.")
#: An update asked for while this process is being stopped (fifth review):
#: refused by the queue, not answered "queued" and then lost with the
#: process.
REFUSED_STOP_Q = ("❌ No update was started: Docksentry is being stopped, "
                  "so nothing was queued either. Start it again once "
                  "Docksentry is running again.")
DEQUEUED = "starting the queued self-update"
DROP_STOPPING = ("⚠️ Docksentry is being stopped, so these queued updates "
                 "did not run: {}. They stay in the update list — start them "
                 "again once Docksentry is running again.")
HELD_PIN = "📌 `{}`: pinned — not updated."
HELD_EXCL = "🚫 `{}`: excluded from updates — not updated."
HELD_PIN_LABEL = "📌 `{}`: has a `docksentry.pin` label — not updated."


def P(name, host, img="nginx:1.25"):
    return {"name": name, "image": img, "host": host,
            "old_version": "1.0.0", "new_version": "1.1.0"}


# ── one engine, three channels ─────────────────────────────────────────
class World:
    """Telegram, Discord and the Web UI on one engine, as main.py wires
    them (T4's row plus T5's handler). Every channel's words are logged
    in order: `tg` for Telegram, `plug` for the notifier (Discord,
    webhooks), `card` for result cards, `toast` for callback answers."""

    def __init__(self, rows):
        import hosts as hostslib
        hostslib.forget_unreachable()
        m.EVENTS.clear()
        del m.STARTED[:]
        del m.THREAD_ERRORS[:]
        del t4.LOG[:]
        t5._patch()
        self.row = t4.Row("multi")
        self.tg, self.eng = self.row.tg, self.row.engine
        self.reg = self.eng.hosts
        self.eng.selfupdate_ctx = self.tg.selfupdate_ctx   # as main.py
        self.cfg = self.row.cfg
        import web_ui
        from audit import AuditLog
        from webauth import SessionStore
        w = t5.Row.__new__(t5.Row)
        w.handler = web_ui.create_handler(
            self.cfg, self.reg.local.checker, self.tg, self.eng.store,
            self.cfg.web_password or None, self.reg.local.backend, self.reg,
            restart_discord=lambda: (True, "", ""))
        w.server = types.SimpleNamespace(
            debug=False, audit=AuditLog(self.cfg), token_seen={},
            sessions=SessionStore(idle_seconds=3600, max_seconds=86400))
        w.cookie = ""
        self.web = w
        self.events = []
        self.ev_lock = threading.Lock()
        self.tg.answer_callback = lambda cid, text: self.log("toast", text)
        self.tg.remove_buttons = lambda *a: None
        self.tg.send_message = lambda text, reply_markup=None, auto=False, \
            _held=False: (self.log("tg", text), True)[1]
        self.tg.api_call = lambda method, data=None, *a, **k: {
            "ok": True, "result": {"message_id": 1}}
        n = self.tg.broadcast.notifier

        def res(name, image, success, detail="", source_url="", **k):
            self.log("card", f"{name} ok={success}")
        n.send_update_result = res
        n.send_message = lambda text, *a, **k: self.log("plug", text)
        n.has_channels = lambda: True
        self.updated = []
        cls = type(self.reg.local.checker)
        self.cls, self.orig_uc = cls, cls.update_container
        self.gate = None
        world = self

        def uc(ch, name, image, *a, **kw):
            key = f"{ch.backend.name}:{name}"
            world.updated.append(key)
            g = world.gate
            if g is not None and key == g[0]:
                world.gate = None
                # The other hosts are busy too while this one is held
                # (P1): every host has its own lock now, and these rows
                # queue another host's container behind the held one. A
                # flow elsewhere holds them, taken and given back raw so
                # nothing here kicks or hands anything on.
                lock = world.eng._update_lock
                others = {h.name for h in world.reg} - {ch.backend.name}
                held = bool(others) and getattr(lock, "try_hosts",
                                                lambda _h: False)(others)
                g[1].set()
                g[2].wait(20)
                if held:
                    lock.release_hosts(others)
            ok, msg = world.orig_uc(ch, name, image, *a, **kw)
            # Into the update history, as the real `update_container`
            # writes it on every outcome: the drain decides "already
            # updated" from it (Q16i).
            cls._save_history(ch, name, image, ok, msg)
            return ok, msg
        cls.update_container = uc
        with open(self.cfg.pending_file, "w") as f:
            json.dump(rows, f)

    def close(self):
        self.cls.update_container = self.orig_uc
        shutil.rmtree(self.row.data, ignore_errors=True)

    def log(self, kind, text):
        with self.ev_lock:
            self.events.append((kind, str(text)))

    def said(self, kind=None, since=0):
        with self.ev_lock:
            return [t for k, t in self.events[since:]
                    if kind is None or k == kind]

    def block_on(self, key):
        entered, release = threading.Event(), threading.Event()
        self.gate = (key, entered, release)
        return entered, release

    def tg_tap(self, data):
        self.tg._handle_callback({"id": "cb", "data": data,
                                  "from": {"id": int(m.USER)},
                                  "message": {"message_id": 9,
                                              "chat": {"id": int(m.CHAT)}}},
                                 self.reg.local.checker)

    def tg_tap_join(self, data):
        k = len(m.STARTED)
        self.tg_tap(data)
        join_from(k)

    def discord(self, name, *opts):
        n, k = len(t4.LOG), len(m.STARTED)
        self.row.do(t4._c(name, *opts))
        join_from(k)
        said = [e[1][3].get("content", "") for e in t4.LOG[n:]
                if e[0] == "rest" and e[1][1] == "PATCH"
                and isinstance(e[1][3], dict)]
        return said[-1] if said else ""

    def web_post(self, path, *form):
        body = urllib.parse.urlencode(list(form)).encode()
        out = self.web.request("POST", path, body, {})
        loc = [x for x in out.decode(errors="replace").split("\r\n")
               if x.lower().startswith("location:")]
        return loc[0].split(":", 1)[1].strip() if loc else out[:120]

    def queue(self):
        return [k for k, _ in self.eng.queued_updates()]

    def history(self, name, success, host=None, ago=0):
        """One update-history row, as `_save_history` writes it, `ago`
        seconds in the past."""
        try:
            with open(self.cfg.history_file, encoding="utf-8") as f:
                rows = json.load(f)
        except (OSError, ValueError):
            rows = []
        row = {"timestamp": time.strftime(
                   "%Y-%m-%d %H:%M:%S", time.localtime(time.time() - ago)),
               "container": name, "image": "x", "success": success,
               "detail": ""}
        if host:
            row["host"] = host
        rows.append(row)
        with open(self.cfg.history_file, "w", encoding="utf-8") as f:
            json.dump(rows, f)

    def pending(self):
        import pending
        return sorted(f"{u.get('name')}@{u.get('host') or 'local'}"
                      for u in (pending.read(self.cfg.pending_file) or []))

    def settle(self, t=15):
        end = time.time() + t
        while time.time() < end:
            t4._join()
            d = getattr(self.eng, "_drainer", None)
            if d is not None:
                d.join(5)
                continue
            if not m.STARTED:
                return True
        return False


# ── the daemon a self-update talks to, stood in for ─────────────────────
class SelfUpdateEnv:
    """Every `docker` call `selfupdate.run` and `swap` make answers from
    here; the helper's launch records what the world looked like at that
    moment, and the 30-second wait for the stop waits on `stopped`.
    `found`: the pull brought a new image. `launch_ok`: the helper
    started; "raise" makes its launch time out, "oserror" fail to run. `stops`: the helper stops
    this process inside the wait — as main.py's SIGTERM handler does, the
    stand-in writes the exit marker first (on `stopped`, or after 10 s);
    False, the wait runs out with nothing having stopped it.
    `at_wait` is the world when the wait began.

    Follow-up of Q16i: the stand-in stops as main.py's handler does since
    then — it sets `selfupdate.stopping` first (where that exists), then
    writes the marker. `marker=False` leaves the marker out (a handler
    whose write failed); `stop_at_launch` begins the stop while the
    helper's launch is still under way, before `launch_ok` answers;
    `helper_pull_ok=False` fails the `docker pull docker:cli` before it,
    "raise" makes it time out;
    `at_helper_pull` runs there, while the self-update holds the lock and
    the swap flag is not up yet. `at_own_pull` runs at the pull of our own
    image, earlier still, and `own_pull_ok=False` fails that pull."""

    def __init__(self, world, found=True, launch_ok=True, stops=True,
                 marker=True, stop_at_launch=False, helper_pull_ok=True,
                 at_helper_pull=None, at_own_pull=None, own_pull_ok=True,
                 helper=False, stop_at=None, ask_takes=0):
        # C8: what the daemon says about the helper when it is asked
        # (`selfupdate.helper_running`): True, False, None, or a function
        # of the seconds since the helper started; `stop_at` begins the
        # stop at that second (the helper stops us late). The seconds are
        # counted, not slept: the 30 s wait and every poll after it.
        self.helper, self.stop_at = helper, stop_at
        # Seconds each question about the helper takes on the clock (a
        # daemon that answers slowly: up to its 10 s timeout).
        self.ask_takes = ask_takes
        self.now, self.asks = 0, []
        self.at_helper_pull = at_helper_pull
        self.at_own_pull, self.own_pull_ok = at_own_pull, own_pull_ok
        self.world, self.found, self.launch_ok = world, found, launch_ok
        self.stops = stops
        self.marker = marker
        self.stop_at_launch = stop_at_launch
        self.helper_pull_ok = helper_pull_ok
        self.at_launch = None
        self.at_wait = None
        self.stopped = threading.Event()

    def stop_now(self):
        """What main.py's SIGTERM handler does first: the event, then the
        exit marker."""
        import selfupdate
        ev = getattr(selfupdate, "stopping", None)
        if ev is not None:
            ev.set()
        if self.marker:
            with open(self.world.cfg.last_exit_file, "w") as f:
                json.dump({"reason": "signal", "signal": "SIGTERM",
                           "ts": time.time(), "done": False}, f)

    def _run(self, args, **kw):
        a = list(args)
        ok = types.SimpleNamespace(returncode=0, stdout="", stderr="")
        if a[:2] == ["docker", "pull"] and a[2:] != ["docker:cli"]:
            if self.at_own_pull:
                self.at_own_pull()
            if not self.own_pull_ok:
                return types.SimpleNamespace(returncode=1, stdout="",
                                             stderr="daemon going down")
        if a == ["docker", "pull", "docker:cli"] and self.at_helper_pull:
            self.at_helper_pull()
        if (a == ["docker", "pull", "docker:cli"]
                and self.helper_pull_ok == "raise"):
            import subprocess
            raise subprocess.TimeoutExpired(a, 120)
        if a == ["docker", "pull", "docker:cli"] and not self.helper_pull_ok:
            return types.SimpleNamespace(returncode=1, stdout="",
                                         stderr="registry unreachable")
        if a[:2] == ["docker", "inspect"]:
            new = "sha256:new" if self.found else "sha256:old"
            return types.SimpleNamespace(returncode=0, stderr="",
                                         stdout=f"{new}||2026-11-21")
        if a[:3] == ["docker", "image", "inspect"]:
            return types.SimpleNamespace(returncode=1, stdout="", stderr="")
        if a[:3] == ["docker", "run", "-d"] and any(
                str(x).endswith("_updater") for x in a):
            w = self.world
            self.at_launch = {
                "queue": w.queue(), "said": w.said(),
                "swap": bool(w.eng._swap_in_flight)}
            if self.stop_at_launch:
                self.stop_now()
            if self.launch_ok == "raise":
                import subprocess
                raise subprocess.TimeoutExpired(a, 30)
            if self.launch_ok == "oserror":
                raise OSError("docker: not found")
            if not self.launch_ok:
                return types.SimpleNamespace(returncode=1, stdout="",
                                             stderr="helper refused")
        return ok

    def __enter__(self):
        import selfupdate
        from update_checker import UpdateChecker as UC
        if getattr(selfupdate, "stopping", None) is not None:
            selfupdate.stopping.clear()
        self._saved = (selfupdate.subprocess, UC.inspect_self,
                       UC._image_config, UC._cgroup_version,
                       UC.image_version_label, time.sleep, selfupdate.run,
                       selfupdate.helper_running, selfupdate._monotonic)
        selfupdate.run = REAL_RUN
        selfupdate._monotonic = lambda: self.now

        def helper_running(own_name, run=None):
            if self.now < 30:
                return False        # the gates before the helper starts
            self.asks.append(self.now)
            answer = (self.helper(self.now) if callable(self.helper)
                      else self.helper)
            self.now += self.ask_takes
            return answer
        selfupdate.helper_running = helper_running
        real_sp, real_sleep = selfupdate.subprocess, time.sleep
        selfupdate.subprocess = types.SimpleNamespace(
            run=self._run, SubprocessError=real_sp.SubprocessError,
            TimeoutExpired=real_sp.TimeoutExpired)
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
        stopped, env = self.stopped, self

        def sleep(seconds):
            if seconds == selfupdate_poll() and env.now >= 30:
                # A poll after the 30 s wait: counted, not slept.
                env.now += seconds
                if env.stop_at is not None and env.now >= env.stop_at:
                    env.stop_now()
                return
            # The helper stops this process inside the 30 s wait.
            if seconds >= 30:
                env.now += seconds
                w = env.world
                env.at_wait = {"queue": w.queue(), "said": w.said(),
                               "swap": bool(w.eng._swap_in_flight)}
                if not env.stops:
                    return
                stopped.wait(10)
                env.stop_now()
                return
            real_sleep(seconds)
        time.sleep = sleep
        return self

    def __exit__(self, *exc):
        import selfupdate
        from update_checker import UpdateChecker as UC
        self.stopped.set()
        if getattr(selfupdate, "stopping", None) is not None:
            selfupdate.stopping.clear()
        (selfupdate.subprocess, ic, imc, cg, ivl, time.sleep,
         selfupdate.run, selfupdate.helper_running,
         selfupdate._monotonic) = self._saved
        UC.inspect_self, UC._image_config = ic, imc
        UC._cgroup_version, UC.image_version_label = cg, ivl
        return False


def selfupdate_poll():
    import selfupdate
    return getattr(selfupdate, "HELPER_POLL", 5)


def join_from(k):
    """Join the threads started since `m.STARTED` had `k` entries, and
    only those: one held at a gate on purpose must not be waited for."""
    for th in list(m.STARTED[k:]):
        th.join(20)


def _has(lines, text):
    return any(text in x for x in lines)


# ── 1. the queue at the swap ───────────────────────────────────────────
def swap_checks():
    import selfupdate
    out = []
    # A: a tap holds; Discord and the Web UI queue behind it; /selfupdate
    # queues too; the tap ends and its release starts the self-update.
    w = World([P("web", "local"), P("web", "nas"),
               P("db", "local", "postgres:16")])
    try:
        with SelfUpdateEnv(w) as env:
            entered, release = w.block_on("local:web")
            w.tg_tap("update_one:web")
            entered.wait(10)
            w.discord("update", ("container", "web"), ("host", "nas"))
            w.web_post("/api/update", ("name", "db"))
            selfupdate.start(w.tg.selfupdate_ctx)
            queued = w.queue()
            release.set()
            end = time.time() + 10
            while env.at_wait is None and time.time() < end:
                time.sleep(0.05)
            at, aw = env.at_launch or {}, env.at_wait or {}
            drop = DROP.format("`web @nas`, `db`")
            # Q16i: named and dropped once the helper has started, not
            # before — a helper that fails must not have cost the queue.
            out.append(("swap behind a tap: once the helper has started, "
                        "every channel is told which queued updates did not "
                        "run, with their hosts",
                        queued == ["nas/web", "db"]
                        and sum(drop in t for t in aw.get("said", [])) == 2,
                        f"queued {queued!r}, said when the wait began "
                        f"{aw.get('said')!r}"))
            out.append(("…not before: at the helper's launch the queue is "
                        "still there and nothing has been said of it",
                        at.get("queue") == ["nas/web", "db"]
                        and not _has(at.get("said", []), drop),
                        f"at launch {at!r}"))
            out.append(("…and the queue is empty once it is named",
                        aw.get("queue") == [],
                        f"queue when the wait began {aw.get('queue')!r}"))
            out.append(("…the swap flag is up already at the launch, so "
                        "nothing can queue in the launch's seconds",
                        at.get("swap") is True, f"at launch {at!r}"))
            out.append(("…nothing of it ran, and both stay pending",
                        w.updated == ["local:web"]
                        and w.pending() == ["db@local", "web@nas"],
                        f"updated {w.updated!r}, pending {w.pending()!r}"))
            # The swap is under way: every way in is refused, not queued.
            n0 = len(w.events)
            w.tg_tap_join("update_one:nas/web")
            tap = w.said("tg", n0)
            r_web = w.web_post("/api/update", ("name", "db"))
            r_bulk = w.web_post("/api/bulk", ("action", "update"),
                                ("names", "db,nas/web"))
            r_dc = w.discord("update", ("container", "web"), ("host", "nas"))
            n1 = len(w.events)
            w.tg_tap_join("update_all")
            all_tg, all_toast = w.said("tg", n1), w.said("toast", n1)
            out.append(("during the swap a tap is refused with the reason, "
                        "not queued",
                        _has(tap, REFUSED_SU) and not _has(tap, "queued —"),
                        f"said {tap!r}"))
            out.append(("…the Web row and bulk buttons say it on the page",
                        r_web == "/?update=restarting"
                        and r_bulk == "/?update=restarting",
                        f"row {r_web!r}, bulk {r_bulk!r}"))
            out.append(("…Discord /update says it",
                        REFUSED_SU in r_dc, f"discord {r_dc!r}"))
            out.append(("…Telegram 'Update all' says it once, its toast says "
                        "not started",
                        sum(REFUSED_SU in t for t in all_tg) == 1
                        and _has(all_toast, "Not started"),
                        f"said {all_tg!r}, toast {all_toast!r}"))
            out.append(("…and the queue stays empty through all of it",
                        w.queue() == [], f"queue {w.queue()!r}"))
            n2 = len(w.events)
            env.stopped.set()
            w.settle(10)
            # The helper stopped this process (the exit marker is there):
            # nothing is said about a swap that is happening, and the
            # lock stays with the process that is going away.
            out.append(("a helper that stops the process: the flag stays "
                        "up, the lock held, no 'did not happen'",
                        w.eng._swap_in_flight is True
                        and w.eng.update_claimed
                        and not _has(w.said(since=n2), NOT_STOPPED),
                        f"flag {w.eng._swap_in_flight!r}, held "
                        f"{w.eng.update_claimed!r}, said "
                        f"{w.said(since=n2)!r}"))
    finally:
        w.close()

    # B: a scheduled pass holds the drainer back; a Discord update queues
    # mid-pass; /selfupdate queues; the host's batch ends with the hand-over.
    w = World([P("web", "local"), P("web", "nas")])
    try:
        with SelfUpdateEnv(w) as env:
            w.eng.hold_drain()
            w.eng.claim_update()
            w.discord("update", ("container", "web"), ("host", "nas"))
            selfupdate.start(w.tg.selfupdate_ctx)
            th = threading.Thread(
                target=w.eng.release_update,
                kwargs={"after": w.tg._run_queued_selfupdate})
            th.start()
            end = time.time() + 10
            while env.at_wait is None and time.time() < end:
                time.sleep(0.05)
            aw = env.at_wait or {}
            out.append(("swap behind a held scheduled pass: named once the "
                        "helper has started, queue empty",
                        _has(aw.get("said", []), DROP.format("`web @nas`"))
                        and aw.get("queue") == [],
                        f"when the wait began {aw!r}"))
            env.stopped.set()
            th.join(10)
            w.eng.let_drain_go()
            w.settle(10)
    finally:
        w.close()

    # C: the helper does not start, or its launch times out (Q16i, h1).
    # Behind a tap, with Discord and the Web UI queued: the queue is not
    # named "did not run" and stays; the flag comes down, the lock is
    # given back, every channel hears that the self-update did not
    # happen, and the queued updates run. A launch that timed out says
    # its start could not be confirmed (follow-up of Q16i): it may have
    # started after all.
    for launch, nh in ((False, NOT_HAPPENED.format("helper refused")),
                       ("raise", NOT_CONFIRMED)):
        w = World([P("web", "local"), P("web", "nas"),
                   P("db", "local", "postgres:16")])
        try:
            with SelfUpdateEnv(w, launch_ok=launch) as env:
                entered, release = w.block_on("local:web")
                w.tg_tap("update_one:web")
                entered.wait(10)
                w.discord("update", ("container", "web"), ("host", "nas"))
                w.web_post("/api/update", ("name", "db"))
                selfupdate.start(w.tg.selfupdate_ctx)
                n0 = len(w.events)
                with contextlib.redirect_stdout(io.StringIO()):
                    release.set()
                    end = time.time() + 10
                    while env.at_launch is None and time.time() < end:
                        time.sleep(0.05)
                    time.sleep(0.5)
                    w.settle(10)
                said = w.said(since=n0)
                tg, plug = w.said("tg", n0), w.said("plug", n0)
                flag, held = w.eng._swap_in_flight, w.eng.update_claimed
                with open(w.cfg.pending_file, "w") as f:
                    json.dump([P("web", "local")], f)
                n1, u1 = len(w.events), len(w.updated)
                w.tg_tap_join("update_one:web")
                w.settle(10)
                tap, again = w.said("tg", n1), w.updated[u1:]
            what = ("does not start" if launch is False
                    else "times out at its launch")
            out.append((f"a helper that {what}: every channel hears the "
                        + ("self-update did not happen" if launch is False
                           else "start could not be confirmed"),
                        _has(tg, nh) and _has(plug, nh),
                        f"telegram {tg!r}, plugins {plug!r}"))
            out.append((f"…the queue is not called 'did not run', and it "
                        f"runs: both queued updates are done",
                        # The two queued ones on their own hosts'
                        # drainers since P1, in no set order between them.
                        not _has(said, "queued updates did not run")
                        and w.updated[:1] == ["local:web"]
                        and sorted(w.updated[1:3]) == ["local:db",
                                                       "nas:web"],
                        f"said {said!r}, updated {w.updated!r}"))
            out.append((f"…flag down, lock free, the next tap runs",
                        flag is False and held is False
                        and again == ["local:web"]
                        and not _has(tap, REFUSED_SU),
                        f"flag {flag!r}, held {held!r}, "
                        f"updated {w.updated!r}, said {tap!r}"))
        finally:
            w.close()

    # C2: started directly on a free lock, a launch that times out or
    # cannot run does not raise out of `start` any more: it is reported.
    for launch, nh in (("raise", NOT_CONFIRMED),
                       ("oserror", NOT_HAPPENED.format("docker: not found"))):
        w = World([P("web", "local")])
        try:
            with SelfUpdateEnv(w, launch_ok=launch):
                raised = None
                with contextlib.redirect_stdout(io.StringIO()):
                    try:
                        selfupdate.start(w.tg.selfupdate_ctx)
                    except Exception as e:              # noqa: BLE001
                        raised = type(e).__name__
                flag, held = w.eng._swap_in_flight, w.eng.update_claimed
                said = w.said()
            what = "times out" if launch == "raise" else "cannot run"
            out.append((f"a helper launch that {what} on a free lock: "
                        f"nothing raises, it is said, flag down, lock free",
                        raised is None and flag is False and held is False
                        and _has(said, nh),
                        f"raised {raised!r}, flag {flag!r}, held {held!r}, "
                        f"said {said!r}"))
        finally:
            w.close()

    # C3: the helper starts, and 30 s later this process is still running
    # (Q16i, h2 a): flag down, lock free, said, and updates run again.
    w = World([P("web", "local")])
    try:
        with SelfUpdateEnv(w, stops=False):
            with contextlib.redirect_stdout(io.StringIO()):
                selfupdate.start(w.tg.selfupdate_ctx)
            tg, plug = w.said("tg"), w.said("plug")
            flag, held = w.eng._swap_in_flight, w.eng.update_claimed
            n0 = len(w.events)
            w.tg_tap_join("update_one:web")
            w.settle(10)
            tap = w.said("tg", n0)
            r = w.web_post("/api/update", ("name", "web"))
        out.append(("a helper that started but never stopped the process: "
                    "every channel hears it did not happen",
                    _has(tg, NOT_STOPPED) and _has(plug, NOT_STOPPED),
                    f"telegram {tg!r}, plugins {plug!r}"))
        out.append(("…flag down, lock free, the next tap runs, the Web UI "
                    "is not sent to 'restarting'",
                    flag is False and held is False
                    and w.updated[:1] == ["local:web"]
                    and not _has(tap, REFUSED_SU)
                    and r != "/?update=restarting",
                    f"flag {flag!r}, held {held!r}, updated {w.updated!r}, "
                    f"said {tap!r}, web {r!r}"))
    finally:
        w.close()

    # D: the other direction of the refusal, on the engine: no swap, a
    # busy lock queues as before.
    w = World([P("web", "local"), P("web", "nas")])
    try:
        w.eng.claim_update()
        _c, outcomes = w.eng.claim_or_queue_many(["web", "nas/web"])
        one = w.eng.claim_or_queue("db")
        w.eng.drop_queued_updates()
        w.eng._swap_in_flight = True
        _c2, outcomes2 = w.eng.claim_or_queue_many(["web", "nas/web"])
        one2 = w.eng.claim_or_queue("db")
        q2 = w.queue()
        w.eng._swap_in_flight = False
        w.eng._update_lock.release()
        out.append(("engine: busy without a swap still queues",
                    [a for _k, a, _p in outcomes] == ["update_queued"] * 2
                    and one[1] == "update_queued",
                    f"outcomes {outcomes!r}, one {one!r}"))
        out.append(("engine: busy during a swap refuses every key, queues "
                    "nothing",
                    [a for _k, a, _p in outcomes2]
                    == ["update_refused_selfupdate"] * 2
                    and one2[:2] == (False, "update_refused_selfupdate")
                    and q2 == [],
                    f"outcomes {outcomes2!r}, one {one2!r}, queue {q2!r}"))
    finally:
        w.close()

    # E: the flag goes up while a request is past its first look at it
    # (Q16i, h2 b): stopped at the pin question, the swap begins, then it
    # goes on. The queue itself refuses, under its own lock.
    for swapping in (True, False):
        for many in (False, True):
            w = World([P("web", "local"), P("db", "local", "postgres:16")])
            try:
                eng = w.eng
                eng.claim_update()
                gate, go = threading.Event(), threading.Event()
                orig = eng.held_back

                def slow(key, *a, _o=orig, _g=gate, _go=go, **k):
                    if key == "db":
                        _g.set()
                        _go.wait(5)
                    return _o(key, *a, **k)
                eng.held_back = slow
                res = {}
                call = ((lambda: eng.claim_or_queue_many(["web", "db"]))
                        if many else (lambda: eng.claim_or_queue("db")))
                th = threading.Thread(target=lambda: res.setdefault(
                    "r", call()))
                th.start()
                gate.wait(5)
                eng._swap_in_flight = swapping
                go.set()
                th.join(5)
                q = w.queue()
                eng._swap_in_flight = False
                eng.drop_queued_updates()
                eng._update_lock.release()
            finally:
                w.close()
            r = res.get("r")
            if many:
                got = [a for _k, a, _p in (r[1] if r else [])]
                want = (["update_refused_selfupdate"] * 2 if swapping
                        else ["update_queued"] * 2)
            else:
                got = list(r[:2]) if r else None
                want = ([False, "update_refused_selfupdate"] if swapping
                        else [False, "update_queued"])
            what = "several" if many else "one"
            if swapping:
                out.append((f"engine: the swap begins while a request for "
                            f"{what} is past its first look: refused, "
                            f"nothing queued",
                            got == want and q == [],
                            f"answer {r!r}, queue {q!r}"))
            else:
                out.append((f"engine: …the same request for {what} without "
                            f"a swap is queued",
                            got == want and sorted(q) == (
                                ["db", "web"] if many else ["db"]),
                            f"answer {r!r}, queue {q!r}"))
    return out


# ── 1b. a stop under way, an unreadable marker, what is left behind ─────
def _su_records(w):
    """The self-update marker's presence, and the update history's rows
    for Docksentry's own container."""
    marker = os.path.exists(w.cfg.selfupdate_marker_file)
    try:
        with open(w.cfg.history_file, encoding="utf-8") as f:
            rows = json.load(f)
    except (OSError, ValueError):
        rows = []
    return marker, [r for r in rows if r.get("container") == "docksentry"]


def _corrected(own):
    """One history row for the self-update, and it no longer claims one."""
    return (len(own) == 1 and own[0].get("success") is False
            and not own[0].get("detail", "").endswith("→ ?)")
            and "did not happen" in own[0].get("detail", ""))


def stop_edge_checks():
    """Follow-up of Q16i, measured on 3d3e681 (scratchpad
    q16irr/probe m1–m3, fu/probe p4):

      * A helper launch that hangs while this process is in fact being
        stopped: the timeout branch said "did not happen", took the flag
        down, and `start` gave the lock back and kicked the drainer — a
        queued update could start in the shutdown.
      * A timeout said "the helper container did not start", which is
        not known there.
      * An exit marker that could not be read (or one with a later
        timestamp) counted as "being stopped": flag up and lock held for
        the life of the process.
      * A self-update that did not happen left its marker (< 1 h: the
        next restart reads as a self-update) and its history row
        `success: True … → ?` behind (the next boot patches the `?`).
    """
    import selfupdate
    out = []

    # A: the stop begins while the helper's launch is under way, and the
    # launch then times out, fails, or cannot run.
    for launch, what in (("raise", "times out"), (False, "fails"),
                         ("oserror", "cannot run")):
        w = World([P("web", "local"), P("web", "nas")])
        try:
            with SelfUpdateEnv(w, launch_ok=launch,
                               stop_at_launch=True) as env:
                entered, release = w.block_on("local:web")
                w.tg_tap("update_one:web")
                entered.wait(10)
                w.discord("update", ("container", "web"), ("host", "nas"))
                selfupdate.start(w.tg.selfupdate_ctx)
                n0 = len(w.events)
                with contextlib.redirect_stdout(io.StringIO()):
                    release.set()
                    end = time.time() + 10
                    while env.at_launch is None and time.time() < end:
                        time.sleep(0.05)
                    time.sleep(0.5)
                    w.settle(10)
                said = w.said(since=n0)
                flag, held = w.eng._swap_in_flight, w.eng.update_claimed
                marker, own = _su_records(w)
                updated, queue = list(w.updated), w.queue()
        finally:
            w.close()
        out.append((f"a helper launch that {what} while the stop is under "
                    f"way: the flag stays up and the lock held",
                    flag is True and held is True,
                    f"flag {flag!r}, held {held!r}"))
        out.append((f"…the queued update does not start in the shutdown "
                    f"({what})",
                    updated == ["local:web"],
                    f"updated {updated!r}"))
        # A hung launch may be the helper stopping us: nothing is said
        # about the self-update, and the queue goes as for a swap. One that
        # failed is not what stops us: since the review of 3999b85 it says
        # the self-update did not happen because of the stop, and names the
        # queue with the stop, not with a restart.
        if launch == "raise":
            words = (not _has(said, "self-update did not happen")
                     and _has(said, DROP.format("`web @nas`")))
        else:
            words = (_has(said, STOPPED_INSTEAD)
                     and _has(said, DROP_STOPPING.format("`web @nas`"))
                     and not _has(said, "restarts now")
                     and not _has(said, "keeps running the current"))
        out.append((f"…the queue is named as not run, and the self-update "
                    f"is reported only if the helper certainly did not "
                    f"start ({what})",
                    words and not _has(said, "could not be confirmed")
                    and queue == [],
                    f"said {said!r}, queue {queue!r}"))
        if launch == "raise":
            out.append(("…a hung launch during the stop keeps the marker and "
                        "the history row: the helper may well be what stops "
                        "us",
                        marker and len(own) == 1
                        and own[0].get("success") is True,
                        f"marker {marker!r}, history {own!r}"))
        else:
            out.append((f"…a helper that certainly did not start takes back "
                        f"the marker and the history row, though the "
                        f"process stops ({what})",
                        not marker and _corrected(own),
                        f"marker {marker!r}, history {own!r}"))

    # A2: started on a free lock, Discord queues `web @nas` behind the
    # self-update while it pulls; the launch then hangs during the stop.
    # No release hands the queue to the drain here, so the swap names it.
    w = World([P("web", "local"), P("web", "nas")])
    try:
        with SelfUpdateEnv(w, launch_ok="raise", stop_at_launch=True,
                           at_helper_pull=lambda: w.discord(
                               "update", ("container", "web"),
                               ("host", "nas"))) as env:
            with contextlib.redirect_stdout(io.StringIO()):
                selfupdate.start(w.tg.selfupdate_ctx)
                w.settle(5)
            at = env.at_launch or {}
            said, queue = w.said(), w.queue()
            flag, held = w.eng._swap_in_flight, w.eng.update_claimed
    finally:
        w.close()
    out.append(("a launch that hangs during the stop, on a free lock: what "
                "queued behind the self-update is named as not run, and "
                "nothing starts",
                at.get("queue") == ["nas/web"]
                and _has(said, DROP.format("`web @nas`")) and queue == []
                and flag is True and held is True and w.updated == [],
                f"at launch {at!r}, said {said!r}, queue {queue!r}, flag "
                f"{flag!r}, held {held!r}, updated {w.updated!r}"))

    # B: the stop is known from the event, not the marker: an exit marker
    # that cannot be read, is not an object, or carries a later timestamp,
    # with nothing stopping us; and a stop whose marker was not written.
    for kind, raw in (("unreadable", "{trunc"), ("not an object", "[1]"),
                      ("dated later", json.dumps(
                          {"reason": "signal", "ts": time.time() + 3600}))):
        w = World([P("web", "local")])
        try:
            with open(w.cfg.last_exit_file, "w", encoding="utf-8") as f:
                f.write(raw)
            with SelfUpdateEnv(w, stops=False):
                with contextlib.redirect_stdout(io.StringIO()):
                    selfupdate.start(w.tg.selfupdate_ctx)
                flag, held = w.eng._swap_in_flight, w.eng.update_claimed
                said = w.said("tg")
        finally:
            w.close()
        out.append((f"an exit marker from before that is {kind}, nothing "
                    f"stops us: flag down, lock free, said",
                    flag is False and held is False
                    and _has(said, NOT_STOPPED),
                    f"flag {flag!r}, held {held!r}, said {said!r}"))
    w = World([P("web", "local")])
    try:
        with SelfUpdateEnv(w, marker=False) as env:
            env.stopped.set()
            with contextlib.redirect_stdout(io.StringIO()):
                selfupdate.start(w.tg.selfupdate_ctx)
            flag, held = w.eng._swap_in_flight, w.eng.update_claimed
            said = w.said()
    finally:
        w.close()
    out.append(("a stop whose exit marker could not be written still keeps "
                "the lock with the process going away",
                flag is True and held is True
                and not _has(said, NOT_STOPPED),
                f"flag {flag!r}, held {held!r}, said {said!r}"))

    # B2: the stop begins in the moment between the end of the wait and
    # the release: asked once more, the lock stays, and a helper that did
    # start keeps its marker and history row — it may be what stops us.
    w = World([P("web", "local")])
    try:
        with SelfUpdateEnv(w, stops=False):
            asked = []
            real = selfupdate._being_stopped

            def late(*a):
                # True only where `_not_happened` asks once more: counting
                # calls broke when the helper pull got a check of its own
                # (review of 3999b85), and then the wait's own check said
                # True and `_not_happened` was never reached.
                asked.append(sys._getframe(1).f_code.co_name)
                return asked[-1] == "_not_happened"
            selfupdate._being_stopped = late
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    selfupdate.start(w.tg.selfupdate_ctx)
            finally:
                selfupdate._being_stopped = real
            flag, held = w.eng._swap_in_flight, w.eng.update_claimed
            said = w.said()
            marker, own = _su_records(w)
    finally:
        w.close()
    out.append(("a stop that begins right after the wait: the lock stays, "
                "nothing says the self-update did not happen, marker and "
                "history row stay",
                "_not_happened" in asked
                and flag is True and held is True
                and not _has(said, NOT_STOPPED)
                and marker and len(own) == 1
                and own[0].get("success") is True,
                f"flag {flag!r}, held {held!r}, said {said!r}, marker "
                f"{marker!r}, history {own!r}"))

    # C: the timeout's own words, and what is left behind on each way out.
    for name, kw, want in (
            ("does not start", dict(launch_ok=False), "corrected"),
            ("cannot run", dict(launch_ok="oserror"), "corrected"),
            ("never stops us", dict(stops=False), "corrected"),
            ("cannot be pulled", dict(helper_pull_ok=False), "corrected"),
            ("times out", dict(launch_ok="raise"), "kept"),
            ("stops us", dict(), "swap")):
        w = World([P("web", "local")])
        try:
            with SelfUpdateEnv(w, **kw) as env:
                if not kw:
                    env.stopped.set()
                log = io.StringIO()
                with contextlib.redirect_stdout(log):
                    selfupdate.start(w.tg.selfupdate_ctx)
                tg, plug = w.said("tg"), w.said("plug")
                marker, own = _su_records(w)
        finally:
            w.close()
        if name == "stops us":
            # The container log is what an operator reads after a restart:
            # a helper that did stop us must not show up there as one that
            # did not (review of 3999b85 — without the wait's own check
            # `_not_happened` keeps the lock just the same, so the log line
            # is the one thing that tells the two apart).
            out.append(("a helper that stops us: the log does not say it "
                        "failed to, nor that the lock is given back",
                        "did not stop us" not in log.getvalue()
                        and "giving the update lock back" not in log.getvalue(),
                        f"log {log.getvalue()[-400:]!r}"))
        if name == "times out":
            out.append(("a launch that times out says its start could not be "
                        "confirmed, to every channel, not that the helper did "
                        "not start",
                        _has(tg, NOT_CONFIRMED) and _has(plug, NOT_CONFIRMED)
                        and not _has(tg + plug, "did not start"),
                        f"telegram {tg!r}, plugins {plug!r}"))
        if want == "corrected":
            out.append((f"a helper that {name}: the self-update marker is "
                        f"gone and the history row no longer claims a "
                        f"self-update",
                        not marker and _corrected(own),
                        f"marker {marker!r}, history {own!r}"))
        else:
            out.append((f"a helper that {name}: marker and history row stay "
                        f"({'unconfirmed' if want == 'kept' else 'the swap'})",
                        marker and len(own) == 1
                        and own[0].get("success") is True
                        and own[0].get("detail", "").endswith("→ ?)"),
                        f"marker {marker!r}, history {own!r}"))

    # E (review of 3999b85, probes P-a..P-c): the stop begins while the
    # helper image is pulled — the pull fails, times out, or succeeds — or
    # during a launch that fails, with `web @nas` queued behind a
    # self-update that started on a free lock. Until then a failed pull
    # gave the lock back and the queued update ran in the shutdown, a
    # successful one launched the helper anyway, and a failed launch named
    # the queue "restarts now" without saying the self-update was off.
    for what, kw in (
            ("the helper pull fails", dict(helper_pull_ok=False)),
            ("the helper pull times out", dict(helper_pull_ok="raise")),
            ("the helper pull succeeds", dict()),
            ("the launch fails", dict(launch_ok=False, stop_at_launch=True)),
            ("the launch cannot run", dict(launch_ok="oserror",
                                           stop_at_launch=True))):
        w = World([P("web", "local"), P("web", "nas")])
        try:
            holder = {}

            def at_pull(stop=not kw.get("stop_at_launch")):
                # Queued first, then the stop: since the fifth review the
                # queue refuses anything new once the stop has begun.
                w.discord("update", ("container", "web"), ("host", "nas"))
                if stop:
                    holder["env"].stop_now()
            env = SelfUpdateEnv(w, at_helper_pull=at_pull, **kw)
            holder["env"] = env
            with env:
                with contextlib.redirect_stdout(io.StringIO()):
                    try:
                        selfupdate.start(w.tg.selfupdate_ctx)
                        raised = None
                    except Exception as e:              # noqa: BLE001
                        raised = f"{type(e).__name__}: {e}"
                    w.settle(5)
                tg, plug = w.said("tg"), w.said("plug")
                flag, held = w.eng._swap_in_flight, w.eng.update_claimed
                marker, own = _su_records(w)
                launched = env.at_launch is not None
                updated, queue = list(w.updated), w.queue()
        finally:
            w.close()
        out.append((f"the stop begins and {what}: the flag stays up, the "
                    f"lock held, the queued update does not start",
                    raised is None and flag is True and held is True
                    and updated == [] and queue == [],
                    f"raised {raised!r}, flag {flag!r}, held {held!r}, "
                    f"updated {updated!r}, queue {queue!r}"))
        if "pull" in what:
            out.append((f"…and the helper is not launched ({what})",
                        not launched, f"launched {launched!r}"))
        out.append((f"…every channel hears the self-update did not happen "
                    f"because of the stop, and the queue is named as not "
                    f"run because of the stop, not a restart ({what})",
                    _has(tg, STOPPED_INSTEAD) and _has(plug, STOPPED_INSTEAD)
                    and _has(tg, DROP_STOPPING.format("`web @nas`"))
                    and not _has(tg + plug, "restarts now")
                    and not _has(tg + plug, "keeps running the current")
                    and not _has(tg + plug, "docker:cli"),
                    f"telegram {tg!r}, plugins {plug!r}"))
        out.append((f"…and marker and history row are taken back ({what})",
                    not marker and _corrected(own),
                    f"marker {marker!r}, history {own!r}"))

    # E2: without a stop, a helper pull that times out is a failed pull:
    # said, records taken back, the lock free again — not an exception.
    w = World([P("web", "local")])
    try:
        with SelfUpdateEnv(w, helper_pull_ok="raise"):
            with contextlib.redirect_stdout(io.StringIO()):
                try:
                    selfupdate.start(w.tg.selfupdate_ctx)
                    raised = None
                except Exception as e:                  # noqa: BLE001
                    raised = f"{type(e).__name__}: {e}"
            tg = w.said("tg")
            flag, held = w.eng._swap_in_flight, w.eng.update_claimed
            marker, own = _su_records(w)
    finally:
        w.close()
    out.append(("a helper pull that times out without a stop is reported as "
                "a failed pull, the lock is free, the records taken back",
                raised is None and flag is False and held is False
                and _has(tg, "docker:cli") and not marker
                and _corrected(own),
                f"raised {raised!r}, flag {flag!r}, held {held!r}, telegram "
                f"{tg!r}, marker {marker!r}, history {own!r}"))

    # F (review of 66de4bb, probe Q1): the stop begins one step earlier,
    # while our own image is pulled — the pull fails (the daemon going down
    # on a host reboot), or it brings nothing new — with `web @nas` queued
    # behind a self-update that started on a free lock. Until then `start`
    # gave the lock back on these ways out and the queued update ran in the
    # shutdown. No helper is involved, so the self-update's own answer
    # stands (pull failed / up to date); the queue is named with the stop.
    for what, kw in (("our own pull fails", dict(own_pull_ok=False)),
                     ("our own pull brings nothing new", dict(found=False))):
        for stop in (True, False):
            w = World([P("web", "local"), P("web", "nas")])
            try:
                holder = {}

                def at_own(stop=stop):
                    # Queued first, then the stop (the queue refuses in a
                    # stop since the fifth review).
                    w.discord("update", ("container", "web"),
                              ("host", "nas"))
                    if stop:
                        holder["env"].stop_now()
                env = SelfUpdateEnv(w, at_own_pull=at_own, **kw)
                holder["env"] = env
                with env:
                    with contextlib.redirect_stdout(io.StringIO()):
                        try:
                            selfupdate.start(w.tg.selfupdate_ctx)
                            raised = None
                        except Exception as e:          # noqa: BLE001
                            raised = f"{type(e).__name__}: {e}"
                        w.settle(5)
                    tg, plug = w.said("tg"), w.said("plug")
                    held = w.eng.update_claimed
                    marker, own = _su_records(w)
                    updated, queue = list(w.updated), w.queue()
            finally:
                w.close()
            if stop:
                out.append((f"the stop begins and {what}: the lock stays "
                            f"held, the queued update does not start",
                            raised is None and held is True
                            and updated == [] and queue == [],
                            f"raised {raised!r}, held {held!r}, updated "
                            f"{updated!r}, queue {queue!r}"))
                out.append((f"…the queue is named as not run because of the "
                            f"stop, and nothing claims a restart or that "
                            f"updates go on ({what})",
                            _has(tg, DROP_STOPPING.format("`web @nas`"))
                            and not _has(tg + plug, "restarts now")
                            and not _has(tg + plug, "queued updates go on")
                            and not _has(tg + plug, STOPPED_INSTEAD),
                            f"telegram {tg!r}, plugins {plug!r}"))
                out.append((f"…and no marker or history row is left "
                            f"({what})", not marker and own == [],
                            f"marker {marker!r}, history {own!r}"))
            else:
                out.append((f"without a stop, {what}: the lock is free and "
                            f"the queued update runs right after",
                            raised is None and held is False
                            and updated == ["nas:web"] and queue == []
                            and not _has(tg + plug, "being stopped"),
                            f"raised {raised!r}, held {held!r}, updated "
                            f"{updated!r}, queue {queue!r}, telegram {tg!r}"))

    # D: main.py's handler sets the event first, before anything that can
    # fail or block.
    import ast
    src = open(os.path.join(HERE, "..", "app", "main.py"),
               encoding="utf-8").read()
    first = None
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.FunctionDef) and node.name == "shutdown":
            first = ast.unparse(node.body[0]) if node.body else None
    out.append(("main.py's SIGTERM handler sets selfupdate.stopping as its "
                "first statement",
                first == "selfupdate.stopping.set()",
                f"first statement {first!r}"))
    return out


@contextlib.contextmanager
def _bot_daemon(env):
    """`check_selfupdate_auto` pulls and inspects our own image through
    telegram_bot's own `subprocess` before it hands over to `swap`: that
    one answers from `env` too."""
    import telegram_bot
    saved = telegram_bot.subprocess
    telegram_bot.subprocess = types.SimpleNamespace(
        run=env._run, TimeoutExpired=saved.TimeoutExpired,
        SubprocessError=saved.SubprocessError)
    try:
        yield
    finally:
        telegram_bot.subprocess = saved


def _auto(w, env, entry):
    """Run the automatic self-update from `entry` and wait for it: the
    scheduler's tick ("scheduled") or the Web UI's button on an install
    without Telegram ("headless"), which since C10 goes through
    `selfupdate.start`, as /selfupdate does. Returns (raised, log)."""
    log = io.StringIO()
    raised = None
    with _bot_daemon(env), contextlib.redirect_stdout(log):
        try:
            if entry == "scheduled":
                w.tg.check_selfupdate_auto(defer_check=True)
            else:
                k = len(m.STARTED)
                w.web_post("/api/selfupdate")
                join_from(k)
        except Exception as e:                          # noqa: BLE001
            raised = f"{type(e).__name__}: {e}"
        w.settle(5)
    return raised, log.getvalue()


def auto_checks():
    """Third review of the self-update edge cases (3999b85, 66de4bb,
    73505a7; scratchpad rv3/probe auto.py, auto2.py), measured on
    73505a7:

      * The automatic self-update — the scheduler's AUTO_SELFUPDATE and
        the Web UI's button on an install without Telegram — handed the
        Telegram bot to `swap` as its context. The bot has no `tell`, the
        AttributeError was swallowed in `_say_everywhere`, and "did not
        happen", "could not be confirmed" and "is being stopped" reached
        no channel at all, after "Auto Self-Update … restarting" had gone
        to every one of them. Only the log had "Could not say …".
      * `check_selfupdate_auto` pulls its own image itself and gives the
        lock back through `release_update`, which asked only the swap
        flag. A stop during that pull, the pull failed (or brought
        nothing new), and a queued `web @nas` ran in the shutdown.
    """
    import selfupdate
    out = []
    # A: every way the swap does not happen, from both automatic entry
    # points: every channel that is switched on hears it, as it heard the
    # announcement. Headless has Telegram off, so the plugins carry it.
    cases = (("its helper's launch times out", dict(launch_ok="raise"),
              NOT_CONFIRMED, False),
             ("its helper does not start (rc≠0)", dict(launch_ok=False),
              NOT_HAPPENED.format("helper refused"), False),
             ("its helper does not start while Docksentry is being stopped",
              dict(launch_ok=False, stop_at_launch=True), STOPPED_INSTEAD,
              True),
             ("the helper does not stop Docksentry within the wait",
              dict(stops=False), NOT_STOPPED, False))
    for what, kw, words, keep in cases:
        for entry in ("scheduled", "headless"):
            w = World([P("web", "local")])
            try:
                if entry == "headless":
                    w.cfg.bot_token = ""
                env = SelfUpdateEnv(w, **kw)
                with env:
                    raised, log = _auto(w, env, entry)
                    tg, plug = w.said("tg"), w.said("plug")
                    held = w.eng.update_claimed
                    flag = w.eng._swap_in_flight
                launched = env.at_launch is not None
            finally:
                w.close()
            heard = (_has(plug, words) and (
                _has(tg, words) if entry == "scheduled" else tg == []))
            # The headless button is the manual door since C10: its
            # announcement is "New image found", not the automatic one.
            announced = _has(plug, "Auto Self-Update"
                             if entry == "scheduled" else "New image found")
            out.append((f"automatic self-update ({entry}), {what}: every "
                        f"channel that heard the restart hears the "
                        f"correction",
                        raised is None and launched and announced and heard
                        and "Could not say" not in log,
                        f"raised {raised!r}, launched {launched!r}, telegram "
                        f"{tg!r}, plugins {plug!r}, log "
                        f"{[x for x in log.splitlines() if 'Could not' in x]!r}"))
            out.append((f"…and the lock is {'kept' if keep else 'free'} "
                        f"({entry}, {what})",
                        held is keep and flag is keep,
                        f"held {held!r}, flag {flag!r}"))

    # A1: the helper image cannot be pulled. The swap answers that through
    # `send_message`, and the automatic path has no asker: in the shared
    # context that is the seam, every channel. In the bot it was Telegram
    # alone — on a headless install nobody.
    for entry in ("scheduled", "headless"):
        w = World([P("web", "local")])
        try:
            if entry == "headless":
                w.cfg.bot_token = ""
            env = SelfUpdateEnv(w, helper_pull_ok=False)
            with env:
                raised, log = _auto(w, env, entry)
                tg, plug = w.said("tg"), w.said("plug")
                held = w.eng.update_claimed
        finally:
            w.close()
        words = "couldn't pull helper image `docker:cli` — registry unreachable"
        out.append((f"automatic self-update ({entry}), the helper image "
                    f"cannot be pulled: the plugins hear it too, the lock is "
                    f"free",
                    raised is None and _has(plug, words) and held is False
                    and (_has(tg, words) if entry == "scheduled"
                         else tg == []),
                    f"raised {raised!r}, held {held!r}, telegram {tg!r}, "
                    f"plugins {plug!r}"))

    # A2: the same corrections from the manual entry points, which ran in
    # the shared context already: typed in Telegram, Discord's command,
    # the Web UI's button with Telegram on. The rows say they agree.
    def typed(w):
        k = len(m.STARTED)
        w.tg._handle_message({"message_id": 1, "text": "/selfupdate",
                              "from": {"id": int(m.USER)},
                              "chat": {"id": int(m.CHAT)}},
                             w.reg.local.checker, None)
        join_from(k)

    def web(w):
        k = len(m.STARTED)
        w.web_post("/api/selfupdate")
        join_from(k)
    manual = (("typed in Telegram", typed),
              ("Discord's /selfupdate", lambda w: w.discord("selfupdate")),
              ("the Web UI's button", web))
    for entry, drive in manual:
        for what, kw, words, keep in cases[1:3]:
            w = World([P("web", "local")])
            try:
                env = SelfUpdateEnv(w, **kw)
                with env:
                    with contextlib.redirect_stdout(io.StringIO()):
                        try:
                            drive(w)
                            raised = None
                        except Exception as e:          # noqa: BLE001
                            raised = f"{type(e).__name__}: {e}"
                        w.settle(5)
                    tg, plug = w.said("tg"), w.said("plug")
                    held = w.eng.update_claimed
                launched = env.at_launch is not None
            finally:
                w.close()
            out.append((f"manual self-update ({entry}), {what}: Telegram "
                        f"and the plugins hear the correction, the lock is "
                        f"{'kept' if keep else 'free'}",
                        raised is None and launched and _has(tg, words)
                        and _has(plug, words) and held is keep,
                        f"raised {raised!r}, launched {launched!r}, held "
                        f"{held!r}, telegram {tg!r}, plugins {plug!r}"))

    # B: a context without `tell` is a programming error, and it shows:
    # until this review `_say_everywhere` printed it and went on.
    bare = types.SimpleNamespace(t=lambda k, **kw: k,
                                 send_message=lambda *a, **k: None)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            selfupdate._say_everywhere(bare, "x")
        raised = None
    except AttributeError as e:
        raised = str(e)
    out.append(("a self-update context without `tell` raises instead of "
                "being swallowed", raised is not None,
                "nothing raised"))

    # C: a stop during the automatic path's pull of our own image. Its
    # release is `release_update`'s: while Docksentry is being stopped
    # that keeps the lock, names the queue with the stop and starts no
    # drainer, whoever releases.
    for what, kw in (("its own pull fails", dict(own_pull_ok=False)),
                     ("its own pull brings nothing new", dict(found=False))):
        for stop in (True, False):
            w = World([P("web", "local"), P("web", "nas")])
            try:
                holder = {}

                def at_own(stop=stop):
                    # Queued first, then the stop (the queue refuses in a
                    # stop since the fifth review).
                    w.discord("update", ("container", "web"),
                              ("host", "nas"))
                    if stop:
                        holder["env"].stop_now()
                env = SelfUpdateEnv(w, at_own_pull=at_own, **kw)
                holder["env"] = env
                with env:
                    raised, _ = _auto(w, env, "scheduled")
                    tg = w.said("tg")
                    held = w.eng.update_claimed
                    updated, queue = list(w.updated), w.queue()
            finally:
                w.close()
            if stop:
                out.append((f"automatic self-update, the stop begins and "
                            f"{what}: the lock stays held, the queued update "
                            f"does not start, the queue is named with the "
                            f"stop",
                            raised is None and held is True
                            and updated == [] and queue == []
                            and _has(tg, DROP_STOPPING.format("`web @nas`"))
                            and not _has(tg, "restarts now"),
                            f"raised {raised!r}, held {held!r}, updated "
                            f"{updated!r}, queue {queue!r}, telegram {tg!r}"))
            else:
                out.append((f"automatic self-update without a stop, {what}: "
                            f"the lock is free and the queued update runs "
                            f"right after",
                            raised is None and held is False
                            and updated == ["nas:web"] and queue == []
                            and not _has(tg, "being stopped"),
                            f"raised {raised!r}, held {held!r}, updated "
                            f"{updated!r}, queue {queue!r}, telegram {tg!r}"))

    # D: the same for a release that has nothing to do with a
    # self-update: a tap ends while Docksentry is being stopped, with
    # `web @nas` queued behind it — and in the second run a /selfupdate
    # queued as well, which the tap's release hands on.
    for with_su in (False, True):
        w = World([P("web", "local"), P("web", "nas")])
        try:
            env = SelfUpdateEnv(w)
            with env:
                entered, release = w.block_on("local:web")
                w.tg_tap("update_one:web")
                entered.wait(10)
                w.discord("update", ("container", "web"), ("host", "nas"))
                if with_su:
                    selfupdate.start(w.tg.selfupdate_ctx)
                queued = w.queue()
                env.stop_now()
                with contextlib.redirect_stdout(io.StringIO()):
                    release.set()
                    w.settle(10)
                tg, plug = w.said("tg"), w.said("plug")
                held = w.eng.update_claimed
                updated, queue = list(w.updated), w.queue()
                pulled = env.at_launch is not None or _has(tg, "Checking")
                waiting = w.eng._queued_selfupdate
        finally:
            w.close()
        if not with_su:
            out.append(("a tap that ends while Docksentry is being stopped: "
                        "the lock stays held and the queued update does not "
                        "start",
                        queued == ["nas/web"] and held is True
                        and updated == ["local:web"] and queue == [],
                        f"queued {queued!r}, held {held!r}, updated "
                        f"{updated!r}, queue {queue!r}"))
            out.append(("…the queue is named as not run because of the "
                        "stop, on every channel",
                        _has(tg, DROP_STOPPING.format("`web @nas`"))
                        and _has(plug, DROP_STOPPING.format("`web @nas`")),
                        f"telegram {tg!r}, plugins {plug!r}"))
        else:
            # Fourth review: "starting the queued self-update" no longer
            # comes first, and the refusal does not speak of a helper.
            out.append(("a self-update queued behind a tap that ends in the "
                        "stop is said not to start because of the stop, "
                        "without pulling anything and without announcing "
                        "its start first; the queue is named, nothing ran",
                        _has(tg, REFUSED_STOPPING)
                        and _has(plug, REFUSED_STOPPING)
                        and not _has(tg + plug, DEQUEUED)
                        and not _has(tg + plug, STOPPED_INSTEAD)
                        and not pulled and waiting is None and held is True
                        and updated == ["local:web"] and queue == []
                        and _has(tg, DROP_STOPPING.format("`web @nas`")),
                        f"telegram {tg!r}, plugins {plug!r}, pulled "
                        f"{pulled!r}, held {held!r}, updated {updated!r}"))

    # E: the stop has begun and the lock is free — nobody holds it. A tap,
    # a drainer kick and a /selfupdate start nothing.
    w = World([P("web", "local"), P("web", "nas")])
    try:
        env = SelfUpdateEnv(w)
        with env:
            env.stop_now()
            with contextlib.redirect_stdout(io.StringIO()):
                claimed = w.eng.claim_update()
                if claimed:
                    w.eng._update_lock.release()
                w.tg_tap_join("update_one:web")
                w.discord("update", ("container", "web"), ("host", "nas"))
                # Kicked on an engine whose drainer only records that it
                # ran: the real one, kicked here, would find the lock
                # refused, sweep on its way out and kick again, forever.
                ran = []
                stub = types.SimpleNamespace(
                    _update_queue=["local/x"], _drainer=None, _drain_holds=0,
                    _update_queue_lock=threading.Lock(),
                    _drain_on_thread=lambda after: ran.append(after))
                kicked = type(w.eng).kick_drain(stub)
                if kicked is not None:
                    kicked.join(5)
                w.settle(5)
                n0 = len(w.events)
                selfupdate.start(w.tg.selfupdate_ctx)
            su = w.said(since=n0)
            held = w.eng.update_claimed
            updated = list(w.updated)
            pulled = env.at_launch is not None
    finally:
        w.close()
    out.append(("while Docksentry is being stopped nothing claims a free "
                "lock: no tap, no queued update, no drainer",
                claimed is False and kicked is None and ran == []
                and updated == [] and held is False,
                f"claimed {claimed!r}, kicked {kicked!r}, ran {ran!r}, updated "
                f"{updated!r}, held {held!r}"))
    out.append(("…and a /selfupdate then says it does not happen because "
                "of the stop, without taking the lock",
                _has(su, REFUSED_STOPPING) and not pulled and held is False
                and not _has(su, "Checking") and not _has(su, STOPPED_INSTEAD),
                f"said {su!r}, launched {pulled!r}, held {held!r}"))
    return out


def stop_queue_checks():
    """Fourth review of the self-update edge cases (scratchpad probe
    p2.py), measured on 2a41a6f: the stop begins while the lock is free
    but something is queued — a scheduled pass held the drainer between
    two of its steps when a tap ended. `kick_drain` only said None in a
    stop, so the end of the pass started nothing and nobody named the
    queue: `web @nas` went with the process, unannounced. The same for a
    request that came in during the stop and was answered "queued"."""
    import selfupdate
    out = []
    for stop in (True, False):
        w = World([P("web", "local"), P("web", "nas")])
        try:
            env = SelfUpdateEnv(w)
            with env:
                w.eng.hold_drain()          # a scheduled pass, mid-way
                entered, release = w.block_on("local:web")
                w.tg_tap("update_one:web")
                entered.wait(10)
                w.discord("update", ("container", "web"), ("host", "nas"))
                release.set()
                w.settle(5)
                queued = w.queue()
                if stop:
                    env.stop_now()
                with contextlib.redirect_stdout(io.StringIO()):
                    kicked = w.eng.let_drain_go()
                    w.settle(10)
                tg, plug = w.said("tg"), w.said("plug")
                updated, queue = list(w.updated), w.queue()
                held = w.eng.update_claimed
        finally:
            w.close()
        if stop:
            out.append(("a queue the stop finds with a free lock, behind a "
                        "held drainer, is named as not run because of the "
                        "stop, on every channel, and nothing runs",
                        queued == ["nas/web"] and kicked is None
                        and queue == [] and updated == ["local:web"]
                        and held is False
                        and _has(tg, DROP_STOPPING.format("`web @nas`"))
                        and _has(plug, DROP_STOPPING.format("`web @nas`")),
                        f"queued {queued!r}, kicked {kicked!r}, queue "
                        f"{queue!r}, updated {updated!r}, held {held!r}, "
                        f"telegram {tg!r}, plugins {plug!r}"))
        else:
            out.append(("…and without a stop the end of the pass runs it",
                        queued == ["nas/web"] and kicked is not None
                        and queue == [] and "nas:web" in updated
                        and not _has(tg + plug, "being stopped"),
                        f"queued {queued!r}, kicked {kicked!r}, queue "
                        f"{queue!r}, updated {updated!r}"))

    # A request that comes in during the stop, with the lock free: the
    # claim says no, and since the fifth review the queue refuses it too,
    # so the next sweep has nothing to name.
    w = World([P("web", "local"), P("web", "nas")])
    try:
        env = SelfUpdateEnv(w)
        with env:
            env.stop_now()
            with contextlib.redirect_stdout(io.StringIO()):
                answer = w.discord("update", ("container", "web"),
                                   ("host", "nas"))
                queued = w.queue()
                n0 = len(w.events)
                w.eng.sweep_queue(w.eng.kick_drain)
                w.settle(5)
            said = w.said(since=n0)
            updated, queue = list(w.updated), w.queue()
    finally:
        w.close()
    out.append(("a request during the stop with the lock free is refused "
                "because of the stop, nothing queued, the next sweep says "
                "nothing, nothing runs",
                REFUSED_STOP_Q in answer and "queued —" not in answer
                and queued == [] and queue == [] and updated == []
                and not _has(said, "being stopped"),
                f"answer {answer!r}, queued {queued!r}, queue {queue!r}, "
                f"updated {updated!r}, said {said!r}"))

    # While a swap is under way the swap names the queue itself, with a
    # restart (`drop_queue_for_swap`); a kick in the stop leaves it to it.
    w = World([P("web", "local"), P("web", "nas")])
    try:
        env = SelfUpdateEnv(w)
        with env:
            w.eng.enqueue_update("nas/web")
            w.eng._swap_in_flight = True
            env.stop_now()
            n0 = len(w.events)
            with contextlib.redirect_stdout(io.StringIO()):
                kicked = w.eng.kick_drain()
            said = w.said(since=n0)
            queue = w.queue()
            w.eng._swap_in_flight = False
    finally:
        w.close()
    out.append(("…but a kick in the stop while the swap is under way leaves "
                "the queue to the swap's own words",
                kicked is None and queue == ["nas/web"]
                and not _has(said, "being stopped"),
                f"kicked {kicked!r}, queue {queue!r}, said {said!r}"))
    return out


def stop_refuse_checks():
    """Fifth review of the self-update edge cases (scratchpad probe
    rvfu5/q1.py), measured on ef42cf3: SIGTERM during a running update.
    The update ends in the stop, its release keeps the lock and names the
    queue. A request after that was answered "queued — position 1", and
    nothing named it again: the sweep returns early while the lock is
    held, so it went with the process without a word. Now the queue
    refuses everything new in a stop, under its own lock, on every way
    in."""
    out = []
    w = World([P("web", "local"), P("web", "nas"),
               P("db", "nas", "postgres:16")])
    try:
        env = SelfUpdateEnv(w)
        with env:
            entered, release = w.block_on("local:web")
            w.tg_tap("update_one:web")
            entered.wait(10)
            env.stop_now()
            with contextlib.redirect_stdout(io.StringIO()):
                release.set()
                w.settle(10)
                held = w.eng.update_claimed
                n0 = len(w.events)
                w.tg_tap_join("update_one:nas/web")
                tap = w.said("tg", n0)
                r_web = w.web_post("/api/update", ("name", "nas/db"))
                r_bulk = w.web_post("/api/bulk", ("action", "update"),
                                    ("names", "nas/db,nas/web"))
                r_dc = w.discord("update", ("container", "db"),
                                 ("host", "nas"))
                n1 = len(w.events)
                w.tg_tap_join("update_all")
                all_tg, all_toast = w.said("tg", n1), w.said("toast", n1)
                queue = w.queue()
                n2 = len(w.events)
                w.eng.sweep_queue(w.eng.kick_drain)
                w.settle(5)
                after = w.said(since=n2)
            updated = list(w.updated)
    finally:
        w.close()
    out.append(("an update that ends in the stop keeps the lock (the case "
                "the sweep cannot reach)", held is True, f"held {held!r}"))
    out.append(("…a tap after it is refused because of the stop, not queued",
                _has(tap, REFUSED_STOP_Q) and not _has(tap, "queued —"),
                f"said {tap!r}"))
    out.append(("…the Web row and bulk buttons send the page to its stop "
                "banner",
                r_web == "/?update=stopping" and r_bulk == "/?update=stopping",
                f"row {r_web!r}, bulk {r_bulk!r}"))
    out.append(("…Discord /update says it",
                REFUSED_STOP_Q in r_dc and "queued" not in r_dc.replace(
                    "nothing was queued", ""),
                f"discord {r_dc!r}"))
    out.append(("…Telegram 'Update all' says it once, its toast says not "
                "started",
                sum(REFUSED_STOP_Q in t for t in all_tg) == 1
                and _has(all_toast, "Not started"),
                f"said {all_tg!r}, toast {all_toast!r}"))
    out.append(("…the queue stays empty, a sweep has nothing to name, and "
                "nothing ran but the first tap",
                queue == [] and not _has(after, "being stopped")
                and updated == ["local:web"],
                f"queue {queue!r}, said after the sweep {after!r}, updated "
                f"{updated!r}"))

    # The engine, for one key and for several, with the lock held and
    # free; a swap under way keeps its own refusal (it names the queue
    # with the restart, and its words are the truer ones then).
    import selfupdate
    w = World([P("web", "local"), P("web", "nas")])
    try:
        rows = {}

        def ask(name, call):
            # A claim that wins is given back at once: the rows below
            # take the lock themselves, and a ratchet mutation that lets
            # a stop claim must turn this red, not hang it.
            r = rows[name] = call()
            if r[0] is True:
                w.eng._update_lock.release()
        try:
            selfupdate.stopping.set()
            ask("free one", lambda: w.eng.claim_or_queue("db"))
            ask("free many", lambda: w.eng.claim_or_queue_many(
                ["web", "nas/web"]))
            got = w.eng._update_lock.acquire(timeout=5)
            ask("held one", lambda: w.eng.claim_or_queue("db"))
            ask("held many", lambda: w.eng.claim_or_queue_many(
                ["web", "nas/web"]))
            w.eng._swap_in_flight = True
            ask("swap one", lambda: w.eng.claim_or_queue("db"))
            ask("swap many", lambda: w.eng.claim_or_queue_many(["web"]))
            w.eng._swap_in_flight = False
            q_stop = w.queue()
            selfupdate.stopping.clear()
            ask("after one", lambda: w.eng.claim_or_queue("db"))
            q_after = w.queue()
            w.eng.drop_queued_updates()
            if got:
                w.eng._update_lock.release()
        finally:
            selfupdate.stopping.clear()
            w.eng._swap_in_flight = False
    finally:
        w.close()

    def _a(r):
        return ([a for _k, a, _p in r[1]] if isinstance(r[1], list)
                else [r[1]])
    stop_ok = all(_a(rows[k]) and set(_a(rows[k])) == {"update_refused_stopping"}
                  and rows[k][0] is False
                  for k in ("free one", "free many", "held one", "held many"))
    out.append(("engine: in a stop one key and several are refused with "
                "the stop's key, lock free or held, nothing queued",
                stop_ok and q_stop == [],
                f"rows {rows!r}, queue {q_stop!r}"))
    out.append(("…a swap under way keeps its own refusal",
                _a(rows["swap one"]) == ["update_refused_selfupdate"]
                and _a(rows["swap many"]) == ["update_refused_selfupdate"],
                f"swap {rows['swap one']!r} / {rows['swap many']!r}"))
    out.append(("…and without a stop the same busy lock queues again",
                rows["after one"][:2] == (False, "update_queued")
                and q_after == ["db"],
                f"after {rows['after one']!r}, queue {q_after!r}"))
    return out


# ── 2. a self-update that finds nothing hands the queue on ──────────────
def handover_checks():
    import selfupdate
    out = []
    w = World([P("web", "local"), P("web", "nas")])
    try:
        with SelfUpdateEnv(w, found=False):
            # The self-update holds the lock while it pulls; two updates
            # queue meanwhile.
            in_pull, go = threading.Event(), threading.Event()
            real_run = selfupdate.subprocess.run

            def run(args, **kw):
                if list(args)[:2] == ["docker", "pull"]:
                    in_pull.set()
                    go.wait(10)
                return real_run(args, **kw)
            selfupdate.subprocess.run = run
            th = threading.Thread(target=selfupdate.start,
                                  args=(w.tg.selfupdate_ctx,))
            th.start()
            in_pull.wait(10)
            r_web = w.web_post("/api/update", ("name", "web"))
            w.discord("update", ("container", "web"), ("host", "nas"))
            queued = w.queue()
            go.set()
            th.join(10)
            # No sweep: only what the release itself starts — one drainer
            # per host since P1, so every one of them.
            for _ in range(20):
                d = w.eng._drainer
                if d is None:
                    break
                d.join(10)
            ran = list(w.updated)
        out.append(("a self-update that finds nothing: what queued during "
                    "it runs right after, without waiting for a sweep",
                    r_web.startswith("/?update=queued")
                    and queued == ["web", "nas/web"]
                    and sorted(ran) == ["local:web", "nas:web"],
                    f"web {r_web!r}, queued {queued!r}, ran {ran!r}"))
        out.append(("…and the lock is free after",
                    not w.eng.update_claimed, "lock still held"))
    finally:
        w.close()
    return out


# ── 3. an entry the batch already did is named ─────────────────────────
def already_done_checks():
    out = []
    # "Update all" runs web, db and nas/web; db and nas/web were queued
    # behind it from the Web UI and come off the queue with nothing left.
    # The history has a success for each since they were queued, so
    # "already updated" is a fact here (Q16i).
    w = World([P("web", "local"), P("db", "local", "postgres:16"),
               P("web", "nas")])
    try:
        entered, release = w.block_on("local:web")
        w.tg_tap("update_all")
        entered.wait(10)
        r = w.web_post("/api/bulk", ("action", "update"),
                       ("names", "db,nas/web"))
        n0 = len(w.events)
        release.set()
        w.settle()
        tg, plug = w.said("tg", n0), w.said("plug", n0)
        out.append(("an entry 'Update all' already did is named, with its "
                    "host, on every channel",
                    r == "/?update=queued&n=2"
                    and _has(tg, ALREADY.format("db"))
                    and _has(tg, ALREADY.format("web @nas"))
                    and _has(plug, ALREADY.format("db"))
                    and _has(plug, ALREADY.format("web @nas")),
                    f"web {r!r}, telegram {tg!r}, plugins {plug!r}"))
        out.append(("…never the nameless 'No pending updates found'",
                    not _has(tg + plug, NAMELESS), f"said {tg + plug!r}"))
    finally:
        w.close()

    # Q16i (h3): the batch's update of db FAILED; "Update all" empties the
    # pending list all the same. The queued db is not "already updated".
    w = World([P("web", "local"), P("db", "local", "postgres:16")])
    try:
        orig = w.orig_uc

        def uc(ch, name, image, *a, **kw):
            if name == "db":
                return False, "pull failed (stand-in)"
            return orig(ch, name, image, *a, **kw)
        w.orig_uc = uc
        entered, release = w.block_on("local:web")
        w.tg_tap("update_all")
        entered.wait(10)
        r = w.web_post("/api/update", ("name", "db"))
        n0 = len(w.events)
        release.set()
        w.settle()
        tg, plug = w.said("tg", n0), w.said("plug", n0)
        out.append(("an entry whose update the batch FAILED is not called "
                    "already updated: named as no longer listed, on every "
                    "channel",
                    r == "/?update=queued&pos=1&host=local"
                    and not _has(tg + plug, ALREADY.format("db"))
                    and _has(tg, NOT_LISTED.format("db"))
                    and _has(plug, NOT_LISTED.format("db")),
                    f"web {r!r}, telegram {tg!r}, plugins {plug!r}"))
    finally:
        w.close()

    # The evidence has to be this key, since it was queued. Each row: the
    # pending entry is gone (no file, or a file without it) and the
    # history says something that is NOT that.
    def gone(w, keys, setup, drop_file=True):
        w.eng.claim_update()
        w.eng.enqueue_updates(keys)
        setup(w)
        if drop_file:
            os.unlink(w.cfg.pending_file)
        else:
            with open(w.cfg.pending_file, "w") as f:
                json.dump([P("web", "local")], f)
        n0 = len(w.events)
        w.eng.release_update()
        w.settle()
        return w.said("plug", n0)

    for what, keys, label, setup, drop_file in (
            ("no history at all, a pending file without it",
             ["db"], "db", lambda w: None, False),
            ("a success for it from before it was queued",
             ["db"], "db", lambda w: w.history("db", True, ago=3600), True),
            ("a success for the same name on another host",
             ["nas/web"], "web @nas", lambda w: w.history("web", True),
             True),
            ("only a failure for it since it was queued",
             ["db"], "db", lambda w: w.history("db", False), True)):
        w = World([P("web", "local"), P("db", "local", "postgres:16"),
                   P("web", "nas")])
        try:
            said = gone(w, keys, setup, drop_file)
        finally:
            w.close()
        out.append((f"gone from the pending list, {what}: named as no "
                    f"longer listed, not as already updated",
                    _has(said, NOT_LISTED.format(label))
                    and not _has(said, ALREADY.format(label))
                    and w.updated == [],
                    f"said {said!r}, updated {w.updated!r}"))
    # The other direction: a success for exactly this key since then.
    for keys, label, setup in (
            (["db"], "db", lambda w: w.history("db", True)),
            (["nas/web"], "web @nas",
             lambda w: w.history("web", True, host="nas"))):
        w = World([P("web", "local"), P("db", "local", "postgres:16"),
                   P("web", "nas")])
        try:
            said = gone(w, keys, setup)
        finally:
            w.close()
        out.append((f"gone, and the history has a success for `{label}` "
                    f"since it was queued: already updated",
                    _has(said, ALREADY.format(label))
                    and not _has(said, NOT_LISTED.format(label)),
                    f"said {said!r}"))
    # The pending file unreadable while the entry waited: named, and not
    # called "already updated".
    w = World([P("web", "local"), P("db", "local", "postgres:16")])
    try:
        w.eng.claim_update()
        w.eng.enqueue_updates(["db"])
        with open(w.cfg.pending_file, "w") as f:
            f.write("[{not json")
        n0 = len(w.events)
        w.eng.release_update()
        w.settle()
        said = w.said("plug", n0)
        out.append(("a queued entry over an unreadable pending list: named, "
                    "not 'already updated'",
                    _has(said, PENDING_UNREADABLE.format("db"))
                    and not _has(said, ALREADY.format("db"))
                    and not _has(said, NAMELESS) and w.updated == [],
                    f"said {said!r}, updated {w.updated!r}"))
    finally:
        w.close()
    return out


# ── 4. the drain's other words ─────────────────────────────────────────
def drain_words_checks():
    out = []
    w = World([P("web", "local"), P("web", "nas")])
    try:
        eng = w.eng
        eng.claim_update()
        eng.enqueue_updates(["nas/web", "web"])
        eng.release_update(kick=False)
        n0 = len(w.events)

        def boom(key):
            raise RuntimeError("socket gone")
        with contextlib.redirect_stdout(io.StringIO()):
            eng.drain_queue(boom, group_of=lambda k: None,
                            say=eng._say_drain)
        said = w.said("plug", n0)
        out.append(("a drained entry that raised is named with its host",
                    _has(said, "❌ `web @nas`: socket gone")
                    and _has(said, "❌ `web`: socket gone"),
                    f"said {said!r}"))
        eng.enqueue_updates(["nas/web", "web"])
        n1 = len(w.events)
        eng.drop_group_mates("g1", group_of=lambda k: "g1")
        said = w.said("plug", n1)
        out.append(("group-mates taken off are named with their hosts",
                    _has(said, "`web @nas`, `web`"), f"said {said!r}"))
    finally:
        w.close()

    # Q16i (h4): the pin list unreadable when the drain gets to two
    # entries: each is named, not two nameless refusals.
    w = World([P("web", "local"), P("web", "nas"),
               P("db", "local", "postgres:16")])
    try:
        w.eng.claim_update()
        w.eng.enqueue_updates(["nas/web", "db"])
        with open(os.path.join(w.cfg.data_dir, "pinned_containers.json"),
                  "w") as f:
            f.write("{not json")
        n0 = len(w.events)
        w.eng.release_update()
        w.settle()
        tg, plug = w.said("tg", n0), w.said("plug", n0)
        out.append(("the drain over an unreadable pin list names each "
                    "entry, on every channel",
                    all(_has(x, PIN_LIST_SKIP.format(n))
                        for x in (tg, plug) for n in ("web @nas", "db"))
                    and not _has(tg + plug, REFUSED_PIN)
                    and w.updated == [],
                    f"telegram {tg!r}, plugins {plug!r}, updated "
                    f"{w.updated!r}"))
        # The same where `run_keys` finds it (unreadable after the drain's
        # own question): named too.
        said = w.eng._drain_skipped_text("nas/web", "pin_list_unreadable")
        out.append(("…and where the update's own pin check finds it",
                    said == PIN_LIST_SKIP.format("web @nas"),
                    f"said {said!r}"))
    finally:
        w.close()

    # A queued entry whose host is no longer managed: the container is
    # named, not only the host.
    w = World([P("web", "local"), P("web", "nas"), P("web", "ghost")])
    try:
        w.eng.claim_update()
        w.eng.enqueue_updates(["ghost/web"])
        n0 = len(w.events)
        w.eng.release_update()
        w.settle()
        said = w.said("plug", n0)
        line = next((x for x in said if "ghost" in x), "")
        out.append(("a queued entry whose host is gone is named with its "
                    "container",
                    line.startswith(HOST_SKIP.format("web @ghost", "ghost",
                                                     ""))
                    and "`nas`" in line and w.updated == [],
                    f"said {said!r}, updated {w.updated!r}"))
    finally:
        w.close()
    from i18n import get_translator
    t = get_translator("en")
    words = {k: t(k) for k in ("update_queue_dropped_selfupdate",
                               "update_queue_skipped_group",
                               "update_already_done",
                               "update_queue_skipped_pinned",
                               "update_queue_skipped_pinned_label",
                               "update_queue_skipped_excluded",
                               "update_queue_skipped_pending_unreadable",
                               "update_refused_selfupdate",
                               "update_queue_skipped_not_listed",
                               "update_queue_skipped_pin_list",
                               "update_queue_skipped_host_unknown",
                               "selfupdate_not_happened",
                               "selfupdate_not_stopped")}
    tapping = [k for k, v in words.items() if "tap" in v.lower()]
    out.append(("no drain sentence tells a channel to tap",
                not tapping, f"say 'tap': {tapping!r}"))
    return out


# ── 5. a held major ────────────────────────────────────────────────────
def major_checks():
    out = []
    PW = t5.P
    for env, name in ((("pin", "local", "web"), "pinned"),
                      (("exclude", ["web"]), "excluded")):
        rec, esc = t5.run_scenario("multi", [
            ("major", "local", "web"), env,
            PW("/api/major_confirm", ("name", "web"), ("action", "confirm"))])
        st = rec["steps"][-1]
        major = rec["state"]["files"].get("major_confirmations.json", "")
        out.append((f"Web: a deferred major {name} since, then confirmed: "
                    f"the page says not updated, nothing ran, the major "
                    f"stays",
                    st.get("http") == "303 | Location: /?update=pinned&n=1"
                    and not [e for e in st.get("events", [])
                             if e.startswith("update_container")]
                    and '"web"' in major and not esc,
                    f"http {st.get('http')!r}, events "
                    f"{st.get('events')!r}, majors {major!r}"))
    # The other direction: nothing holds it, the page goes home and the
    # update runs.
    rec, esc = t5.run_scenario("multi", [
        ("major", "local", "web"),
        PW("/api/major_confirm", ("name", "web"), ("action", "confirm"))])
    st = rec["steps"][-1]
    out.append(("Web: a deferred major nothing holds: confirmed, it runs",
                st.get("http") == "303 | Location: /"
                and "update_container@local:web" in st.get("events", []),
                f"http {st.get('http')!r}, events {st.get('events')!r}"))

    # Telegram: the held answer brings Confirm/Skip back.
    for setup in m.SETUPS:
        for env, said in ((("pin", "local", "web"), HELD_PIN.format("web")),
                          (("exclude", ["web"]), HELD_EXCL.format("web")),
                          (("label", "local", "web", "docksentry.pin",
                            "true"), HELD_PIN_LABEL.format("web"))):
            rec, esc = t3.run_scenario(setup, [
                ("major", "local", "web"), env,
                ("tap", "confirm_major:web")])
            st = rec["steps"][-1]
            line = next((x for x in st["out"] if said in x), "")
            out.append((f"[{setup}] Telegram: a held major ({env[0]}) "
                        f"brings Confirm/Skip back",
                        "→confirm_major:web" in line
                        and "→reject_major:web" in line
                        and rec["state"]["majors"] == {"local": ["web"]}
                        and not esc,
                        f"out {st['out']!r}"))
        rec, esc = t3.run_scenario(setup, [
            ("major", "local", "web"), ("raw_pins", b"{not json"),
            ("tap", "confirm_major:web")])
        st = rec["steps"][-1]
        line = next((x for x in st["out"] if "pin list" in x), "")
        out.append((f"[{setup}] Telegram: a major refused over an unreadable "
                    f"pin list brings Confirm/Skip back",
                    "→confirm_major:web" in line and "→reject_major:web" in line,
                    f"out {st['out']!r}"))
    return out


# ── 5c. no label read after the netns snapshot failed ──────────────────
def snapshot_label_checks():
    out = []
    LABELS = "{{json .Config.Labels}}"
    NETNS = "{{.HostConfig.NetworkMode}}"
    for host, key in (("dead", "dead/web"), ("local", "web")):
        row = t3.Row("multi")
        try:
            with contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                if host != "local":
                    row.do(("add_pending", "web", "nginx:1.25", host))
                for b in row.backends.values():
                    del b.calls[:]
                row.do(("tap", f"update_one:{key}"))
                t3._join()
            calls = [c[0] for c in row.backends[host].calls]
        finally:
            shutil.rmtree(row.data, ignore_errors=True)
        at = next((i for i, c in enumerate(calls) if NETNS in c), None)
        after = [c for c in calls[at + 1:]] if at is not None else []
        asked = any(LABELS in c for c in after)
        if host == "dead":
            out.append(("a tap whose netns snapshot timed out on a dead host "
                        "does not ask that host for labels too",
                        at is not None and not asked,
                        f"calls {calls!r}"))
        else:
            out.append(("…while one whose snapshot answered still reads its "
                        "labels before the update",
                        at is not None and asked, f"calls {calls!r}"))
    return out


# ── C8. the helper that is slow, not gone ──────────────────────────────
def helper_wait_checks():
    """After the 30 s wait the daemon is asked whether the helper runs.
    Running: the lock stays and it is asked again every few seconds, five
    minutes at most; gone: as before; no answer or still running at the
    cap: a sentence of its own, marker and history row stay, the lock goes
    back. Measured before the fix (forget-records-race): after 30 s the
    marker and the history row were taken back and "did not happen" said
    while the helper went on and stopped us a little later."""
    import selfupdate
    out = []
    UNSETTLED = ("⚠️ The self-update is not settled: {} seconds after it "
                 "started, the helper has neither stopped Docksentry nor "
                 "reported back")

    def case(**kw):
        w = World([P("web", "local")])
        pb = []
        real_pb = selfupdate._policy_back_unstopped
        selfupdate._policy_back_unstopped = lambda *a, **k: pb.append(1)
        try:
            with SelfUpdateEnv(w, stops=False, **kw) as env:
                with contextlib.redirect_stdout(io.StringIO()):
                    selfupdate.start(w.tg.selfupdate_ctx)
                flag, held = w.eng._swap_in_flight, w.eng.update_claimed
                said = w.said("tg")
                marker, own = _su_records(w)
                ended = env.now
                asks = list(env.asks)
                stopping = selfupdate.stopping.is_set()
        finally:
            selfupdate._policy_back_unstopped = real_pb
            w.close()
        return dict(flag=flag, held=held, said=said, marker=marker,
                    own=own, now=ended, asks=asks, stopping=stopping,
                    policy_back=len(pb))

    # A: the helper runs on and stops us at 45 s: nothing is said, records
    # and lock stay with the process that goes away.
    r = case(helper=True, stop_at=45)
    out.append(("C8: a helper that runs on and stops us at 45 s: not said "
                "to have failed, marker and history row stay, flag and "
                "lock stay",
                r["stopping"] and not _has(r["said"], "did not happen")
                and not _has(r["said"], "not settled")
                and r["marker"] and len(r["own"]) == 1
                and r["own"][0].get("success") is True
                and r["flag"] is True and r["held"] is True,
                f"{r!r}"))
    out.append(("C8: …it was asked at 30 s and again every 5 s until the "
                "stop began, and not again after it",
                r["asks"] == [30, 35, 40] and r["now"] == 45,
                f"asks {r['asks']!r}, now {r['now']!r}"))
    # B: runs for ever: held for 5 minutes, then its own sentence.
    r = case(helper=True)
    out.append(("C8: a helper that runs for ever: after 5 minutes the "
                "sentence about a helper that is not settled, on every "
                "channel",
                _has(r["said"], UNSETTLED.format("300")) and r["now"] == 300,
                f"said {r['said']!r}, now {r['now']!r}"))
    out.append(("C8: …marker and history row stay, the flag is down and "
                "the lock is given back (never for the life of the "
                "process)",
                r["marker"] and len(r["own"]) == 1
                and r["own"][0].get("success") is True
                and r["flag"] is False and r["held"] is False
                and not _has(r["said"], "did not happen"),
                f"{r!r}"))
    # B3: the helper still runs at the cap, so the lent `always` stays on
    # this container and its log stays for a later start to read (the spec
    # accepts that the records stay); only a helper that is GONE hands the
    # policy back (D). Not driven anywhere before this.
    out.append(("C8: …at the cap the helper still runs: the policy it lent "
                "is not put back, the log is not taken",
                r["policy_back"] == 0, f"{r!r}"))
    # B4: the helper stops us LATE, after the cap, when the lock went back
    # and an update may be under way (a drain entry, the scheduler).
    w = World([P("web", "local")])
    try:
        with SelfUpdateEnv(w, stops=False, helper=True) as env:
            with contextlib.redirect_stdout(io.StringIO()):
                selfupdate.start(w.tg.selfupdate_ctx)
            back = w.eng.claim_update()           # an update begins
            env.stop_now()                        # the helper stops us now
            new_refused = not w.eng.claim_update()
            w.eng.release_update(kick=False)      # the running one ends
            # Measured here: a release while this process is being
            # stopped keeps the lock with it (nothing may start in the
            # last seconds), as it does for a swap under way.
            after_release = w.eng.update_claimed
            flag = w.eng._swap_in_flight
            said = w.said("tg")
    finally:
        w.close()
    out.append(("C8: a late stop after the cap, while an update runs: the "
                "claim was free at the cap, nothing new may start once the "
                "stop began, the running update's release leaves the lock "
                "with the process that goes, and nothing says 'did not "
                "happen' or 'not settled' a second time",
                back and new_refused and after_release and flag is False
                and sum("neither stopped Docksentry" in x for x in said) == 1
                and not _has(said, "did not happen"),
                f"back {back}, refused {new_refused}, released "
                f"{after_release}, flag {flag}, said {said!r}"))
    # B2: the same, with a daemon that takes 10 s over every answer: held
    # for 5 minutes on the clock, not for 5 minutes of sleeps.
    r = case(helper=True, ask_takes=10)
    out.append(("C8: a helper that runs for ever behind a daemon that takes "
                "10 s per answer: the hold ends at 5 minutes on the clock "
                "(not ~13)",
                300 <= r["now"] < 300 + 20 and len(r["asks"]) < 25
                and r["flag"] is False and r["held"] is False
                and _has(r["said"], "neither stopped Docksentry"),
                f"now {r['now']!r}, {len(r['asks'])} asks, {r['said']!r}"))
    # C: gone at the first look: as before.
    r = case(helper=False)
    out.append(("C8: a helper that is gone at 30 s: as before, said that "
                "it did not happen, marker and row taken back",
                _has(r["said"], NOT_STOPPED) and not r["marker"]
                and _corrected(r["own"]) and r["flag"] is False
                and r["held"] is False and r["asks"][:1] == [30],
                f"{r!r}"))
    # D: running first, gone at 60 s: did not happen after the wait it
    # took (60 s).
    r = case(helper=lambda now: now < 60)
    out.append(("C8: a helper that runs and then ends without stopping us "
                "at 60 s: did not happen, said with the seconds waited",
                _has(r["said"], "still running 60 seconds later")
                and not r["marker"] and _corrected(r["own"])
                and r["flag"] is False and r["held"] is False
                and r["policy_back"] == 1,
                f"{r!r}"))
    # E: no answer: not known, nothing taken back, lock back.
    r = case(helper=None)
    out.append(("C8: no answer about the helper: the sentence of its own, "
                "records stay, lock back, asked once",
                _has(r["said"], "neither stopped Docksentry")
                and r["marker"] and len(r["own"]) == 1
                and r["own"][0].get("success") is True
                and r["flag"] is False and r["held"] is False
                and r["asks"] == [30],
                f"{r!r}"))
    # F: the answer goes away in the middle.
    r = case(helper=lambda now: True if now < 50 else None)
    out.append(("C8: an answer that stops coming after a while ends the "
                "wait with the same sentence, records stay",
                _has(r["said"], "neither stopped Docksentry")
                and r["marker"] and r["flag"] is False,
                f"{r!r}"))
    # G: a new self-update stays refused while the helper runs (the
    # lock is back, the helper is not).
    w = World([P("web", "local")])
    try:
        with SelfUpdateEnv(w, stops=False, helper=True):
            with contextlib.redirect_stdout(io.StringIO()):
                selfupdate.start(w.tg.selfupdate_ctx)
            n0 = len(w.events)
            with contextlib.redirect_stdout(io.StringIO()):
                selfupdate.start(w.tg.selfupdate_ctx)
            said = w.said("tg", n0)
    finally:
        w.close()
    out.append(("C8: a second self-update asked while that helper still "
                "runs is refused",
                _has(said, "Not now: a self-update is still checking"),
                f"said {said!r}"))
    # H: the stop begins just as the cap is reached: it is the helper's,
    # flag and lock stay, nothing is said about an unsettled self-update.
    w = World([P("web", "local")])
    try:
        ctx = w.tg.selfupdate_ctx
        ctx._swap_in_flight = True
        selfupdate.stopping.set()
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                selfupdate._not_settled(ctx, 300)
        finally:
            selfupdate.stopping.clear()
        flag, said = ctx._swap_in_flight, w.said("tg")
        ctx._swap_in_flight = False
    finally:
        w.close()
    out.append(("C8: a stop that begins as the cap is reached keeps flag "
                "and lock and says nothing about an unsettled helper",
                flag is True and not _has(said, "not settled"),
                f"flag {flag!r}, said {said!r}"))
    # I: the time is a figure a person reads: the counter moves in 5 s
    # steps, 50 s said "0.833333 minutes", and rounded minutes then said
    # "0.8 minutes" with a decimal point in every language. Whole seconds.
    for secs, want in ((30, "30 seconds"), (50, "50 seconds"),
                       (300, "300 seconds"), (95, "95 seconds")):
        w = World([P("web", "local")])
        try:
            ctx = w.tg.selfupdate_ctx
            ctx._swap_in_flight = True
            with contextlib.redirect_stdout(io.StringIO()):
                selfupdate._not_settled(ctx, secs)
            said = w.said("tg")
            ctx._swap_in_flight = False
        finally:
            w.close()
        out.append((f"C8: the unsettled sentence after {secs} s says "
                    f"'{want}', no fraction",
                    _has(said, want + " after it started")
                    and not any(re.search(r"\d\.\d", str(x))
                                for x in said),
                    f"said {said!r}"))
    return out


def main():
    m._TMP_ROOT = tempfile.mkdtemp(prefix="selfupdate-swap-queue-")
    failed = 0
    sink = io.StringIO()
    try:
        for part in (swap_checks, stop_edge_checks, auto_checks,
                     stop_queue_checks, stop_refuse_checks,
                     handover_checks,
                     already_done_checks,
                     drain_words_checks, major_checks,
                     snapshot_label_checks, helper_wait_checks):
            try:
                with contextlib.redirect_stdout(sink):
                    results = part()
            except Exception as e:                      # noqa: BLE001
                results = [(f"{part.__name__} ran to the end", False,
                            f"{type(e).__name__}: {e}")]
            for label, ok, detail in results:
                print(f"  {'PASS' if ok else 'FAIL'}  {label}")
                if not ok:
                    print(f"      → {detail}")
                    failed += 1
    finally:
        shutil.rmtree(m._TMP_ROOT, ignore_errors=True)
    print("FAIL" if failed else "PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
