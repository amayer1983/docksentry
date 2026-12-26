#!/usr/bin/env python3
"""The helper that watches a new version is not to be touched (F8, 02.12.).

Since F8 the self-update helper `<own>_updater` stays up to 280 s after
`docker run -d` (our image's healthcheck) and watches the new version
before it removes `<own>_old`. Four things the last F8 review found,
each driven here through the real code with the daemon stood in:

- A second self-update inside that window — /selfupdate, the Web UI
  button, AUTO_SELFUPDATE — went through `_prepare_helper`, whose
  `docker rm -f <own>_updater` kills the helper that is still watching:
  no verdict, no rollback, and a later swap's `rm -f <own>_old` takes
  the original backup with it. Now no second self-update starts while
  the helper watches, and `_prepare_helper` leaves a helper that runs
  alone.
- Whether the helper still watches was read from its log alone. A
  helper that went away mid-watch (daemon restart, reboot, removed by
  hand) left a log with the watch line and no verdict, and /restart was
  refused for up to HEALTH_WAIT_MAX + 120 s with nothing watching
  (review probe: True at 60, 600 and 1000 s). The daemon is asked first
  now; only where it does not answer does the log decide.
- AUTO_SELFUPDATE skips an image that was rolled back, and nobody was
  told. The rollback message says so now, where the id was kept; once
  that image runs outside a watch, the id is forgotten.
- The Telegram restart button answered "Restarting…" and removed its
  buttons before /restart said "not now".

And the recovery texts that said `<name>_old` "stays as it is", while
the next update of `<name>` removes it; since A1 (11.12.2026) the next
update holds it, and the texts say that.
"""
import ast
import contextlib
import glob
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types

APP = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, APP)

import selfupdate  # noqa: E402
import selfrestart  # noqa: E402
import telegram_bot  # noqa: E402
import discord_bot  # noqa: E402
import version as _version  # noqa: E402
from i18n import get_translator  # noqa: E402
from update_checker import UpdateChecker as _UC  # noqa: E402

checks = {}
EN = get_translator("en")

OWN = "ds"
HELPER = f"{OWN}_updater"
OLD_ID = "sha256:" + "01" * 32
NEW_ID = "sha256:" + "ab" * 32

#: What the daemon says when asked whether the helper runs.
HELPER_SAYS = {
    "runs": (0, "true\n", ""),
    "stopped": (0, "false\n", ""),
    "gone": (1, "", "Error: No such object: ds_updater\n"),
    "gone_podman": (125, "", "Error: no such container ds_updater\n"),
    "silent": (1, "", "Cannot connect to the Docker daemon at "
                      "unix:///var/run/docker.sock. Is the docker daemon "
                      "running?\n"),
    "timeout": None,
}


def _answer(state, args):
    said = HELPER_SAYS[state]
    if said is None:
        raise subprocess.TimeoutExpired(args, 10)
    return types.SimpleNamespace(returncode=said[0], stdout=said[1],
                                 stderr=said[2])


def _asks_helper(args):
    """Is `args` (with or without the leading `docker`) an inspect of
    the helper container?"""
    a = list(args)
    if a[:1] == ["docker"]:
        a = a[1:]
    return a[:1] == ["inspect"] and a[-1:] == [HELPER]


WDIR = tempfile.mkdtemp(prefix="ds-f8window-")
HLOG = os.path.join(WDIR, "selfupdate_helper.log")
WATCH = selfupdate.HELPER_WATCH_LINE + "\n0123456789ab\n"
KEPT = WATCH + selfupdate.HELPER_KEPT_LINE + "\n"


def set_log(text, age=60):
    """The helper log holds `text`, last written `age` s ago (None: no
    log at all — a helper without the data directory mounted)."""
    if os.path.exists(HLOG):
        os.unlink(HLOG)
    if text is None:
        return
    with open(HLOG, "w", encoding="utf-8") as f:
        f.write(text)
    when = time.time() - age
    os.utime(HLOG, (when, when))


class Checker:
    def _own_container_name(self):
        return OWN


class Daemon:
    """The local backend: the helper as `helper` says, and a restart
    policy of unless-stopped for every other inspect."""

    def __init__(self, helper):
        self.helper = helper

    def run(self, args, timeout=None, **kw):
        if _asks_helper(args):
            return _answer(self.helper, args)
        return types.SimpleNamespace(returncode=0, stdout="unless-stopped\n",
                                     stderr="")


def _cfg(**kw):
    return types.SimpleNamespace(
        language="en", selfupdate_helper_log=HLOG,
        restart_request_file=os.path.join(WDIR, "restart_request.json"),
        **kw)


#: `docker` calls that went around the bot's backend, which /restart
#: is to ask. Answered as a daemon that is not there.
ESCAPED = []


@contextlib.contextmanager
def _no_docker_of_its_own():
    def trap(args, **kw):
        ESCAPED.append(list(args))
        return types.SimpleNamespace(returncode=1, stdout="",
                                     stderr=HELPER_SAYS["silent"][2])
    real = subprocess.run
    subprocess.run = trap
    try:
        yield
    finally:
        subprocess.run = real


# ── /restart asks the daemon whether the helper is still there ───────
def restart_both(helper, log, age=60):
    """The real Telegram `restart_self` and Discord `_cmd_restart_self`.
    {front: (went down, what was said)}."""
    set_log(log, age)
    cfg = _cfg()
    downs, said = [], []
    real_down = selfrestart.go_down
    selfrestart.go_down = lambda *a, **k: downs.append(1)
    try:
        tg_self = types.SimpleNamespace(backend=Daemon(helper), config=cfg,
                                        t=EN, send_message=said.append)
        with _no_docker_of_its_own():
            telegram_bot.TelegramBot.restart_self(tg_self, Checker())
        tg = (bool(downs), " ".join(said))
        dc_self = types.SimpleNamespace(
            config=cfg, t=EN, checker=Checker(),
            _backend_for=lambda host: Daemon(helper))
        with _no_docker_of_its_own():
            answer = discord_bot.DiscordBot._cmd_restart_self(dc_self)
        dc = (bool(getattr(dc_self, "_shutdown_after_answer", False)),
              answer or "")
    finally:
        selfrestart.go_down = real_down
    return {"Telegram": tg, "Discord": dc}


def _each(result, name, want_down):
    for front, (down, _said) in result.items():
        checks[f"{front}: {name}"] = down is want_down


# The review's probe: a log with the watch line and no verdict, and no
# helper left. Until now /restart was refused until 1030 s had passed.
for _age in (60, 600, 1000):
    _each(restart_both("gone", WATCH, _age),
          f"a watch log {_age} s old with no helper left: /restart goes "
          f"down", True)
_each(restart_both("gone_podman", WATCH),
      "…Podman's 'no such container' is the same answer", True)
_each(restart_both("stopped", WATCH),
      "a helper that has stopped no longer watches: /restart goes down",
      True)
# The other direction: a helper that runs still watches.
_r = restart_both("runs", WATCH)
_each(_r, "a helper that runs, its log watching: /restart stays up", False)
for _front, (_down, _said) in _r.items():
    checks[f"…{_front} says why, and to try again"] = (
        "self-update" in _said and "again" in _said)
_each(restart_both("runs", None),
      "a helper that runs without a log (no data mount): /restart stays up",
      False)
_each(restart_both("runs", KEPT),
      "a helper that runs but has kept the new version: /restart goes down",
      True)
# No answer from the daemon: the log decides, as before.
_each(restart_both("silent", WATCH),
      "no answer from the daemon, a fresh watch log: /restart stays up",
      False)
_each(restart_both("timeout", WATCH),
      "…an inspect that times out is no answer either", False)
_each(restart_both("silent", WATCH, 1030),
      "…and a watch log nobody wrote to for 1030 s: /restart goes down",
      True)
_each(restart_both("silent", None),
      "…and no log at all: /restart goes down", True)
checks["/restart asks its own backend, never a docker of its own"] = (
    not ESCAPED)


# ── the Telegram restart button asks before it answers ───────────────
def press(helper, log):
    """The real `_cb_restart_self` on the restart button. What happened,
    in order."""
    set_log(log)
    events = []
    fake = types.SimpleNamespace(
        config=_cfg(), backend=Daemon(helper), t=EN,
        remove_buttons=lambda chat, msg: events.append(("buttons gone",)),
        answer_callback=lambda cid, text: events.append(("toast", text)),
        send_message=lambda text, **kw: events.append(("said", text)))
    fake.restart_self = (
        lambda checker=None: telegram_bot.TelegramBot.restart_self(
            fake, checker))
    real_down = selfrestart.go_down
    selfrestart.go_down = lambda *a, **k: events.append(("down",))
    try:
        with _no_docker_of_its_own():
            telegram_bot.TelegramBot._cb_restart_self(
                fake, {"id": "cb1"}, "restart_self", 1, 42, 7, Checker(),
                None)
    finally:
        selfrestart.go_down = real_down
    return events


_ev = press("runs", WATCH)
checks["restart button while the helper watches: the buttons stay"] = (
    ("buttons gone",) not in _ev)
checks["…no 'Restarting…'"] = ("toast", EN("restart_running")) not in _ev
checks["…the tap is answered, so the button stops spinning"] = any(
    e[0] == "toast" for e in _ev)
checks["…and the chat hears at once that a self-update is checking"] = (
    ("said", EN("restart_selfupdate_watching")) in _ev
    and ("down",) not in _ev)
checks["…the button asks the bot's backend too"] = not ESCAPED
_ev = press("gone", None)
checks["restart button with no helper watching: buttons go, "
       "'Restarting…', down"] = (
    ("buttons gone",) in _ev and ("toast", EN("restart_running")) in _ev
    and ("down",) in _ev)


# ── no second self-update while the helper watches ───────────────────
IMAGE_CFG = {"Entrypoint": ["python3", "/app/main.py"], "Cmd": None,
             "Labels": {"org.opencontainers.image.version": "3.0.1"},
             "Healthcheck": None}


def _inspect_self():
    return {"Name": f"/{OWN}", "Image": OLD_ID,
            "Created": "2026-11-29T00:00:00Z",
            "Config": {"Image": "repo/ds:latest", "Env": [], "Labels": {},
                       "Healthcheck": None,
                       "Entrypoint": ["python3", "/app/main.py"],
                       "Cmd": None},
            "HostConfig": {}, "Mounts": []}


class Engine:
    def __init__(self):
        self.selfupdate_ctx = None

    def kick_drain(self):
        pass

    def kick_cleanup(self):
        pass

    def drop_queue_for_swap(self, key=None):
        pass


def _ctx(said):
    cfg = _cfg(
        data_dir=WDIR, docker_stop_timeout=60,
        selfupdate_marker_file=os.path.join(WDIR, "selfupdate_marker.json"),
        selfupdate_rollback_file=os.path.join(WDIR, "rolled_back.json"),
        history_file=os.path.join(WDIR, "history.json"))
    return types.SimpleNamespace(
        engine=Engine(), config=cfg, t=lambda k, **kw: f"<{k}>",
        send_message=lambda text, **kw: said.append(text),
        tell=lambda text, skip=(): said.append(text),
        _update_lock=threading.Lock(), _queued_selfupdate=None,
        _swap_in_flight=False)


#: C8: which call of our own image hangs ("pull", "inspect", or None), and
#: the timeout each was given.
HANG = [None]
SEEN_TIMEOUT = {}

#: The build date the daemon gives the pulled image.
CREATED = ["2026-12-02T00:00:00Z"]

#: True: `docker inspect` gives the pulled image's id bare, as the Podman
#: CLI does (`docker` an alias for it; measured, Podman 4.9.3).
BARE = [False]


@contextlib.contextmanager
def _daemon(helper, calls):
    """`docker` for the self-update code: the helper as `helper` says,
    pulls work, the pulled image is NEW_ID, and the helper's own
    `docker run` is refused (so a swap stops right there)."""
    def run(args, **kw):
        a = list(args)
        calls.append(a)
        if _asks_helper(a):
            return _answer(helper, a)
        if a[:2] == ["docker", "pull"] and a[2:] != ["docker:cli"]:
            SEEN_TIMEOUT["pull"] = kw.get("timeout")
            if HANG[0] == "pull":
                raise subprocess.TimeoutExpired(a, kw.get("timeout") or 0)
        if a[:2] == ["docker", "pull"]:
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        if a[:3] == ["docker", "inspect", "--format"] and "{{.Id}}" in a[3]:
            SEEN_TIMEOUT["inspect"] = kw.get("timeout")
            if HANG[0] == "inspect":
                raise subprocess.TimeoutExpired(a, kw.get("timeout") or 0)
            _nid = NEW_ID[len("sha256:"):] if BARE[0] else NEW_ID
            return types.SimpleNamespace(
                returncode=0, stdout=f"{_nid}||{CREATED[0]}",
                stderr="")
        if a[:3] == ["docker", "image", "inspect"]:
            return types.SimpleNamespace(
                returncode=0,
                stdout=json.dumps([{"Id": NEW_ID, "Config": IMAGE_CFG}]),
                stderr="")
        if a[:3] == ["docker", "run", "-d"]:
            return types.SimpleNamespace(returncode=1, stdout="",
                                         stderr="refused here")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    saved = (selfupdate.subprocess.run, telegram_bot.subprocess,
             _UC.__dict__["inspect_self"], _UC.__dict__["image_version_label"],
             _UC.__dict__["_image_config"], _UC.__dict__["_cgroup_version"],
             _version.VERSION)
    selfupdate.subprocess.run = run
    telegram_bot.subprocess = types.SimpleNamespace(
        run=run, TimeoutExpired=subprocess.TimeoutExpired,
        SubprocessError=subprocess.SubprocessError)
    _UC.inspect_self = staticmethod(lambda *a, **k: _inspect_self())
    _UC.image_version_label = staticmethod(lambda *a, **k: "3.0.1")
    _UC._image_config = staticmethod(lambda ref: dict(IMAGE_CFG))
    _UC._cgroup_version = classmethod(lambda cls, backend=None: "2")
    _version.VERSION = "3.0.0"
    try:
        yield
    finally:
        (selfupdate.subprocess.run, telegram_bot.subprocess,
         _UC.inspect_self, _UC.image_version_label, _UC._image_config,
         _UC._cgroup_version, _version.VERSION) = saved


def _clean():
    for f in ("selfupdate_marker.json", "history.json", "rolled_back.json"):
        p = os.path.join(WDIR, f)
        if os.path.exists(p):
            os.unlink(p)


def _pulled(calls):
    return ["docker", "pull", "repo/ds:latest"] in calls


def _removed_helper(calls):
    return ["docker", "rm", "-f", HELPER] in calls


def selfupdate_now(helper, log, age=60):
    """A /selfupdate (or the Web UI button) through the real
    `selfupdate.start`. (calls, said, ctx)."""
    set_log(log, age)
    _clean()
    calls, said = [], []
    ctx = _ctx(said)
    out = io.StringIO()
    with _daemon(helper, calls), contextlib.redirect_stdout(out):
        selfupdate.start(ctx)
    return calls, said, ctx


_c, _s, _x = selfupdate_now("runs", WATCH)
checks["a second /selfupdate while the helper watches pulls nothing"] = (
    not _pulled(_c))
checks["…and leaves the watching helper alone (no rm -f <own>_updater)"] = (
    not _removed_helper(_c))
checks["…and says a self-update is still checking the new version"] = (
    "<selfupdate_helper_watching>" in _s)
checks["…and writes neither a marker nor a history row"] = not (
    os.path.exists(_x.config.selfupdate_marker_file)
    or os.path.exists(_x.config.history_file))
checks["…and gives the update lock back"] = not _x._update_lock.locked()
_c, _s, _x = selfupdate_now("runs", None)
checks["…also a helper that runs without a log (no data mount)"] = (
    not _pulled(_c) and not _removed_helper(_c)
    and "<selfupdate_helper_watching>" in _s)
_c, _s, _x = selfupdate_now("silent", WATCH)
checks["no answer from the daemon, a fresh watch log: no second "
       "self-update either"] = (not _pulled(_c) and not _removed_helper(_c)
                                and "<selfupdate_helper_watching>" in _s)
# The other direction: with no helper watching, it goes on as before.
for _state, _log, _why in (("gone", WATCH, "a watch log, no helper left"),
                           ("stopped", WATCH, "a helper that has stopped"),
                           ("silent", None, "no answer and no log")):
    _c, _s, _x = selfupdate_now(_state, _log)
    checks[f"/selfupdate with {_why}: pulls and goes on to the swap"] = (
        _pulled(_c) and _removed_helper(_c)
        and "<selfupdate_helper_watching>" not in _s)


def auto_now(helper, log, refused=None, running=OLD_ID, min_age=0,
             labels=None, backend=None, **cfg_kw):
    """The real `_check_selfupdate_auto_locked` (AUTO_SELFUPDATE only: the
    Web UI button and /selfupdate are one door, `selfupdate.start`, since
    C10). `min_age`: MIN_IMAGE_AGE_DAYS; `labels`: the labels of our own
    container. (swapped, calls, printed, cfg)."""
    set_log(log)
    _clean()
    calls, swapped = [], []
    cfg = _cfg(deferred_check_file=os.devnull, min_image_age_days=min_age,
               selfupdate_refused_file=os.path.join(WDIR, "refused.json"),
               **cfg_kw)
    if os.path.exists(cfg.selfupdate_refused_file):
        os.unlink(cfg.selfupdate_refused_file)
    if refused:
        with open(cfg.selfupdate_refused_file, "w") as f:
            json.dump({"image_id": refused, "version": "3.0.1",
                       "ts": time.time()}, f)
    fake = types.SimpleNamespace(
        t=lambda k, **kw: f"<{k}>", config=cfg,
        announce_urgent=lambda *a, **k: None)
    fake._selfupdate_ctx = lambda: fake
    if backend is not None:
        fake.backend = backend

    def _swap(*a, **k):
        swapped.append(a)
        a[0]._swap_in_flight = True

    real_swap, real_hist = selfupdate.swap, selfupdate.save_history
    selfupdate.swap = _swap
    selfupdate.save_history = lambda *a, **k: None
    out = io.StringIO()
    try:
        with _daemon(helper, calls), contextlib.redirect_stdout(out):
            real_self = _UC.inspect_self
            if running != OLD_ID or labels:
                base = _inspect_self()
                base["Image"] = running
                if labels:
                    base["Config"]["Labels"] = dict(labels)
                _UC.inspect_self = staticmethod(lambda *a, **k: base)
            try:
                telegram_bot.TelegramBot._check_selfupdate_auto_locked(fake)
            finally:
                _UC.inspect_self = real_self
    finally:
        selfupdate.swap, selfupdate.save_history = real_swap, real_hist
    return bool(swapped), calls, out.getvalue(), cfg


_sw, _c, _p, _ = auto_now("runs", WATCH)
checks["AUTO_SELFUPDATE while the helper watches: no pull, no swap"] = (
    not _sw and not _pulled(_c))
checks["…and the log says why"] = "still" in _p and "self-update" in _p
_sw, _c, _p, _ = auto_now("gone", WATCH)
checks["AUTO_SELFUPDATE with no helper left: pulls and swaps as before"] = (
    _sw and _pulled(_c))
# The question is the bot's own backend's (T5: no docker escapes). The
# plain `docker` of this stand-in says the helper is gone; the backend
# says it runs: nothing may be pulled.
_sw, _c, _p, _ = auto_now("gone", WATCH, backend=Daemon("runs"))
checks["AUTO_SELFUPDATE asks its own backend whether the helper runs, "
       "not a docker of its own"] = not _sw and not _pulled(_c)

# C8: the pull of our own image uses PULL_TIMEOUT like every other pull
# and a timeout is said, not raised (it ended in a traceback, with
# "checking" as the last word seen). The inspect after it has a timeout
# of its own and is caught too. On every door: /selfupdate, the Web UI
# button and Discord go through `selfupdate.start`, the automatic check
# and the Web UI button with Telegram off through the bot's own path.
for _hang, _what in (("pull", "the pull"), ("inspect", "the inspect after it")):
    set_log(None)
    _clean()
    _s2, _c2 = [], []
    _x2 = _ctx(_s2)
    _x2.config.pull_timeout = 777
    HANG[0] = _hang
    _raised = None
    try:
        with _daemon("gone", _c2), contextlib.redirect_stdout(io.StringIO()):
            selfupdate.start(_x2)
    except BaseException as _e:                          # noqa: BLE001
        _raised = type(_e).__name__
    HANG[0] = None
    checks[f"C8: /selfupdate, {_what} hangs: nothing raises, the person is "
           f"told, no marker, no swap, lock back"] = (
        _raised is None
        and any(t.startswith("<selfupdate_failed") for t in _s2)
        and not _x2._update_lock.locked()
        and not os.path.exists(_x2.config.selfupdate_marker_file)
        and not any(a[:3] == ["docker", "run", "-d"] for a in _c2))
    checks[f"C8: …the pull got PULL_TIMEOUT (777 s), the inspect a timeout "
           f"of its own ({_what})"] = (
        SEEN_TIMEOUT.get("pull") == 777
        and (_hang == "pull" or isinstance(SEEN_TIMEOUT.get("inspect"),
                                           (int, float))))
    set_log(None)
    _clean()
    _calls3 = []
    HANG[0] = _hang
    _raised = None
    try:
        _sw, _c3, _p3, _ = auto_now("gone", None)
    except BaseException as _e:                          # noqa: BLE001
        _raised, _sw, _p3 = type(_e).__name__, True, ""
    HANG[0] = None
    checks[f"C8: the automatic check, {_what} hangs: no swap, a log line, "
           f"nothing raised"] = (
        _raised is None and not _sw and "FAILED" in _p3)
checks["C8: …and with the config's PULL_TIMEOUT left alone it is 1800 s, "
       "not 300"] = SEEN_TIMEOUT.get("pull") == 1800

# C4: while this version still watches itself after a start beside a
# cut-off self-update (`single_instance.settling`), the next helper would
# begin with `rm -f <n>_old`, the only way back. The settle thread held,
# not run, so the state is the real one of the pair thread.
import single_instance  # noqa: E402

_held_c4 = []


@contextlib.contextmanager
def _settling():
    _saved = single_instance.SPAWN
    single_instance.SPAWN = _held_c4.append
    try:
        # A tree from before C4 has no such thread: the doors then go.
        _begin = getattr(single_instance, "_start_pair_thread", None)
        if _begin:
            _begin(lambda: None, settle=True)
        yield
    finally:
        single_instance.SPAWN = _saved
        for _fn in list(_held_c4):
            _fn()
        _held_c4.clear()


with _settling():
    _sw, _c, _p, _ = auto_now("gone", WATCH)
checks["C4: AUTO_SELFUPDATE while this version still watches itself: no "
       "pull, no swap, a log line"] = (
    not _sw and not _pulled(_c) and "watches itself" in _p)
_sw, _c, _p, _ = auto_now("gone", WATCH)
checks["C4: …once that watch is over, it goes again"] = _sw and _pulled(_c)


def swap_now(helper):
    """The real `selfupdate.swap`, past the gates (the daemon answered
    only by now). (calls, said, ctx)."""
    set_log(None)
    _clean()
    calls, said = [], []
    ctx = _ctx(said)
    out = io.StringIO()
    with _daemon(helper, calls), contextlib.redirect_stdout(out):
        selfupdate.save_history(ctx, OWN, "repo/ds:latest", "2026-11-29",
                                "2026-12-02")
        selfupdate.swap(ctx, _inspect_self(), OWN, "repo/ds:latest")
    return calls, said, ctx


_c, _s, _x = swap_now("runs")
checks["a swap that finds the helper running does not remove it"] = (
    not _removed_helper(_c))
checks["…launches no second helper"] = not any(
    a[:3] == ["docker", "run", "-d"] for a in _c)
checks["…says a self-update is still checking the new version"] = (
    "<selfupdate_helper_watching>" in _s)
checks["…takes its marker back and lowers the swap flag"] = (
    not os.path.exists(_x.config.selfupdate_marker_file)
    and _x._swap_in_flight is False)
_c, _s, _x = swap_now("stopped")
checks["a swap with the old helper stopped removes it, as before"] = (
    _removed_helper(_c))


# ── AUTO_SELFUPDATE and a rolled-back image ──────────────────────────
_note = {"version": "3.0.1", "image": "repo/ds:latest", "reason": "exited",
         "image_id": NEW_ID}
try:
    _with = selfupdate.rollback_message(EN, _note, "3.0.0", "", skipped=True)
    _without = selfupdate.rollback_message(EN, _note, "3.0.0", "",
                                           skipped=False)
except TypeError:
    _with = _without = ""
checks["the rollback message says AUTO_SELFUPDATE leaves this version "
       "out, and /selfupdate can try it again"] = (
    "automatic" in _with and "/selfupdate" in _with)
checks["…only where the image id was kept"] = bool(_without) and (
    "/selfupdate" not in _without)

_main = ast.parse(open(os.path.join(APP, "main.py"), encoding="utf-8").read())
_kept_as = {t.id for n in ast.walk(_main) if isinstance(n, ast.Assign)
            and isinstance(n.value, ast.Call)
            and getattr(n.value.func, "attr", "") == "remember_refused"
            for t in n.targets if isinstance(t, ast.Name)}
checks["…and main.py says it from what remember_refused answered"] = any(
    isinstance(n, ast.Call) and getattr(n.func, "attr", "") ==
    "rollback_message" and any(
        k.arg == "skipped" and isinstance(k.value, ast.Name)
        and k.value.id in _kept_as for k in n.keywords)
    for n in ast.walk(_main))

_sw, _c, _p, _acfg = auto_now("gone", WATCH, refused=NEW_ID, running=NEW_ID)
checks["once the refused image runs outside a watch, its id is "
       "forgotten"] = not os.path.exists(_acfg.selfupdate_refused_file)
_sw, _c, _p, _acfg = auto_now("gone", WATCH, refused=NEW_ID, running=OLD_ID)
checks["…while the old version runs it stays, and the image is not "
       "taken"] = os.path.exists(_acfg.selfupdate_refused_file) and not _sw
# Review of 1391caf: the ids in two forms. The refused file holds
# `sha256:…`; with the Podman CLI the ids the automatic check compares
# are bare hex (measured, Podman 4.9.3: `podman inspect` and `podman
# image inspect` give the same hex without the prefix, the compat API
# and the Docker CLI with it). Compared as strings, the refused image
# was taken again on every tick and never forgotten.
BARE[0] = True
try:
    _sw, _c, _p, _acfg = auto_now("gone", WATCH, refused=NEW_ID,
                                  running=OLD_ID[len("sha256:"):])
    checks["F12 review: AUTO_SELFUPDATE leaves the refused image out when "
           "the CLI gives its id bare"] = (
        not _sw and "skipped" in _p
        and os.path.exists(_acfg.selfupdate_refused_file))
    _sw, _c, _p, _acfg = auto_now("gone", WATCH, refused=NEW_ID,
                                  running=NEW_ID[len("sha256:"):])
    checks["F12 review: …and forgets it once it runs, by its bare id"] = (
        not os.path.exists(_acfg.selfupdate_refused_file))
finally:
    BARE[0] = False
_sw, _c, _p, _acfg = auto_now("gone", WATCH, refused="sha256:" + "cd" * 32,
                              running=OLD_ID[len("sha256:"):])
checks["F12 review, other way: another refused image does not hold back "
       "this one"] = _sw and os.path.exists(_acfg.selfupdate_refused_file)

# ── the recovery texts say what the next update does ─────────────────
_files = sorted(glob.glob(os.path.join(APP, "lang", "*.json")))
_langs = {os.path.basename(f)[:-5]: json.load(open(f, encoding="utf-8"))
          for f in _files}
checks["sixteen languages"] = len(_langs) == 16
for _key in ("recovery_kept_running_beside", "recovery_kept_both",
             "recovery_rollback_unfinished"):
    checks[f"{_key}: names the container whose updates stop while "
           f"`{{old}}` is there, in every language"] = all(
        d.get(_key, "").count("{name}") == 2 and "{old}" in d.get(_key, "")
        for d in _langs.values())
checks["recovery_old_beside: names the container whose updates "
       "stop while it is there, in every language"] = all(
    "{name}" in d.get("recovery_old_beside", "") for d in _langs.values())
for _key in ("recovery_old_beside", "recovery_kept_running_beside",
             "recovery_kept_both", "recovery_rollback_unfinished"):
    _txt = _langs["en"].get(_key, "")
    # Decision of 11.12.2026: the next update holds it (A1), so the
    # text no longer says it removes it, nor to rename it first.
    checks[f"en {_key}: says it stays until the reader removes it, and "
           f"that updates stop meanwhile"] = (
        "until you remove it yourself" in _txt
        and "updates of `{name}` stop while it is there" in _txt
        and "next update" not in _txt and "rename" not in _txt)
_rec = ast.parse(open(os.path.join(APP, "recovery.py"),
                      encoding="utf-8").read())
_beside = [n for n in ast.walk(_rec) if isinstance(n, ast.Call)
           and n.args and isinstance(n.args[0], ast.Constant)
           and n.args[0].value == "recovery_old_beside"]
checks["recovery.py hands recovery_old_beside the container's name"] = (
    bool(_beside) and all(any(k.arg == "name" for k in n.keywords)
                          for n in _beside))

# ── the Web UI button and /selfupdate are one door (C10) ─────────────
# The button with Telegram off used to run the automatic check with
# `asked=True`; it goes through `selfupdate.start` now (the table of
# doors is test_selfupdate_one_door.py). What stays here: the automatic
# check alone leaves a rolled-back image out, and goes past nothing a
# helper that still watches.
_sw, _c, _p, _ = auto_now("gone", WATCH, refused=NEW_ID)
checks["AUTO_SELFUPDATE leaves a rolled-back image out"] = (
    not _sw and "skipped" in _p)
_sw, _c, _p, _ = auto_now("runs", WATCH, refused=NEW_ID)
checks["…and does not go past a helper that still watches"] = (
    not _sw and not _pulled(_c))


def _calls_to(path, attr):
    tree = ast.parse(open(os.path.join(APP, path), encoding="utf-8").read())
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call)
            and getattr(n.func, "attr", "") == attr]


def _asked(call):
    return any(k.arg == "asked" for k in call.keywords)


checks["web_ui.py: nothing calls the automatic check any more"] = not (
    _calls_to("web_ui.py", "check_selfupdate_auto"))
_sched = _calls_to("scheduler.py", "check_selfupdate_auto")
checks["scheduler.py: the scheduled check passes no `asked`"] = (
    bool(_sched) and not any(_asked(n) for n in _sched))

# ── MIN_IMAGE_AGE_DAYS counts for Docksentry on the automatic path ───
from datetime import datetime as _dt, timedelta as _td, timezone as _tz  # noqa: E402
_today = _dt.now(_tz.utc).strftime("%Y-%m-%dT00:00:00Z")
_old_day = (_dt.now(_tz.utc) - _td(days=40)).strftime("%Y-%m-%dT00:00:00Z")
CREATED[0] = _today
_sw, _c, _p, _ = auto_now("gone", None, min_age=7)
checks["OPS-12: a fresh image is held back by MIN_IMAGE_AGE_DAYS: no swap"] = (
    not _sw)
checks["…it is pulled (the next tick finds it still different)"] = _pulled(_c)
checks["…and the log says it is held and why"] = (
    "held back" in _p and "MIN_IMAGE_AGE_DAYS" in _p)
_sw, _c, _p, _ = auto_now("gone", None, min_age=7, bot_token="t",
                          chat_id="1")
checks["…with a chat the line names /selfupdate and the button"] = (
    "/selfupdate or the Web UI button takes it now" in _p)
_sw, _c, _p, _ = auto_now("gone", None, min_age=7, bot_token="",
                          chat_id="")
checks["…without any chat command it names only the button"] = (
    "held back" in _p and "the Web UI button takes it now" in _p
    and "/selfupdate" not in _p)
_sw, _c, _p, _ = auto_now("gone", None, min_age=0)
checks["…with MIN_IMAGE_AGE_DAYS at 0 it swaps as before"] = _sw
CREATED[0] = _old_day
_sw, _c, _p, _ = auto_now("gone", None, min_age=7)
checks["…an image older than the limit swaps"] = _sw
CREATED[0] = _today
_sw, _c, _p, _ = auto_now("gone", None, min_age=0,
                          labels={"docksentry.min-age": "5"})
checks["…docksentry.min-age on our own container counts too"] = not _sw
_sw, _c, _p, _ = auto_now("gone", None, min_age=30,
                          labels={"docksentry.min-age": "0"})
checks["…and a label of 0 lifts the global limit"] = _sw
CREATED[0] = "2026-12-02T00:00:00Z"

#: How each language names the Web UI (as its other texts do).
WEB_UI = {"en": "Web UI", "de": "Web-UI", "es": "interfaz web",
          "fr": "interface web", "it": "interfaccia web",
          "nl": "webinterface", "pl": "Web UI", "pt": "interface web",
          "ru": "веб-интерфейс", "uk": "вебінтерфейс", "tr": "web arayüz",
          "ar": "واجهة الويب", "hi": "वेब UI", "ja": "Web UI",
          "ko": "Web UI", "zh": "Web UI"}
checks["selfupdate_not_alive_skip names /selfupdate and the Web UI "
       "button, in every language"] = set(_langs) == set(WEB_UI) and all(
    "/selfupdate" in d.get("selfupdate_not_alive_skip", "")
    and WEB_UI[lang] in d.get("selfupdate_not_alive_skip", "")
    for lang, d in _langs.items())
_with = selfupdate.rollback_message(EN, _note, "3.0.0", "", skipped=True)
checks["…and the English rollback message says so"] = (
    "/selfupdate" in _with and "Web UI" in _with)


# ── one CLI asks whether the helper runs ─────────────────────────────
# /restart and the automatic check asked the bot's backend, /selfupdate
# and `_prepare_helper` a plain `docker` of their own. Here the two
# disagree: every gate is to give the local backend's answer.
import container_backend as _cb  # noqa: E402


class LocalCLI:
    """The local backend: the helper as `helper` says, everything else
    handed on as plain `docker` (the stood-in daemon)."""

    def __init__(self, helper):
        self.helper = helper

    def run(self, args, timeout=None, **kw):
        if _asks_helper(args):
            return _answer(self.helper, args)
        return subprocess.run(["docker", *args], capture_output=True,
                              text=True, timeout=timeout)


@contextlib.contextmanager
def _local_backend(helper):
    saved = _cb._default_backend
    _cb._default_backend = LocalCLI(helper)
    try:
        yield
    finally:
        _cb._default_backend = saved


for _backend_says, _docker_says, _watching in (("runs", "gone", True),
                                               ("gone", "runs", False)):
    _r = restart_both(_backend_says, WATCH)
    _restart_up = not any(down for down, _said in _r.values())
    with _local_backend(_backend_says):
        _c, _s, _x = selfupdate_now(_docker_says, WATCH)
        _su_refused = not _pulled(_c)
        _sw, _ac, _p, _ = auto_now(_docker_says, WATCH)
        _c2, _s2, _x2 = swap_now(_docker_says)
        _swap_refused = "<selfupdate_helper_watching>" in _s2
    _why = (f"local backend says the helper is {_backend_says}, plain "
            f"docker says {_docker_says}")
    checks[f"{_why}: /restart {'stays up' if _watching else 'goes down'}"] \
        = _restart_up is _watching
    checks[f"…/selfupdate {'refuses' if _watching else 'goes on'} the same"] \
        = _su_refused is _watching
    checks[f"…AUTO_SELFUPDATE {'waits' if _watching else 'goes on'} the "
           f"same"] = (not _sw) is _watching
    checks[f"…and the swap {'leaves' if _watching else 'replaces'} the "
           f"helper the same"] = _swap_refused is _watching

# ── no update of another container while the helper watches (P02) ────
# With AUTO_SELFUPDATE the new version ran its deferred pass 3 s after it
# booted, inside the watch; rolled back for `unhealthy` minutes later, it
# was killed mid-recreate (pre-tag audit of 3.0). Every update waits now,
# and so does the deferred pass.
class Flip:
    """The local backend: the helper runs for the first `n` asks, then is
    gone; our own name by HOSTNAME. Every ask is recorded in `log`."""

    def __init__(self, n, log):
        self.n, self.log = n, log

    def run(self, args, timeout=None, **kw):
        if _asks_helper(args):
            self.log.append("ask")
            self.n -= 1
            return _answer("runs" if self.n >= 0 else "gone", args)
        if args[:3] == ["inspect", "--format", "{{.Name}}"]:
            return types.SimpleNamespace(returncode=0, stdout=f"/{OWN}\n",
                                         stderr="")
        self.log.append(("other", list(args)))
        return types.SimpleNamespace(returncode=1, stdout="", stderr="")


@contextlib.contextmanager
def _flip_world(n, log):
    """`Flip` as the local backend, HOSTNAME set, `time.sleep` recorded
    into `log` instead of waited."""
    saved = (_cb._default_backend, time.sleep, os.environ.get("HOSTNAME"))
    _cb._default_backend = Flip(n, log)
    time.sleep = lambda s: log.append(("sleep", s))
    os.environ["HOSTNAME"] = "abc123"
    try:
        yield
    finally:
        _cb._default_backend, time.sleep = saved[0], saved[1]
        if saved[2] is None:
            os.environ.pop("HOSTNAME", None)
        else:
            os.environ["HOSTNAME"] = saved[2]


def _update_through_gate(log):
    """The real `update_container` of `web`, everything after the gate
    stood in: what happened, in order, in `log`."""
    c = _UC.__new__(_UC)
    c.config = _cfg()
    c._would_kill_self = lambda n: False
    c.is_monitor_only = lambda *a, **k: False
    c.get_container_labels = lambda n: {}
    c._debug = c._save_history = lambda *a, **k: None
    c._update_standalone = lambda name, image, netns_name=None: (
        log.append(("update", name)) or (True, "OK"))
    c._fallback_loss_note = lambda: ""
    with contextlib.redirect_stdout(io.StringIO()):
        return c.update_container("web", "nginx:1.26")


def _sleeps(log):
    return [e[1] for e in log if isinstance(e, tuple) and e[0] == "sleep"]


set_log(WATCH)
_ev = []
with _flip_world(3, _ev):
    _r = _update_through_gate(_ev)
_up = [i for i, e in enumerate(_ev) if e == ("update", "web")]
checks["F9 P02: an update while the helper watches waits for it, then "
       "runs"] = (
    _r == (True, "OK") and len(_up) == 1
    and _ev.count("ask") == 4 and _up[0] > max(
        i for i, e in enumerate(_ev) if e == "ask")
    and _sleeps(_ev) == [selfupdate.__dict__.get("WATCH_POLL", 5)] * 3)
for _how, _log in (("no helper log", None), ("a log with the verdict", KEPT)):
    set_log(_log)
    _ev = []
    with _flip_world(3, _ev):
        _r = _update_through_gate(_ev)
    checks[f"F9 P02, other way: {_how} — the update runs at once, the "
           f"daemon not asked"] = (
        _r == (True, "OK") and "ask" not in _ev and not _sleeps(_ev)
        and ("update", "web") in _ev)



# F12: the daemon first, then the log's age. A watch log older than
# HEALTH_WAIT_MAX + 120 s — or one that looks that old because the clock
# jumped forward — let an update go ahead beside a helper the daemon
# still said runs (delta audit of 3.0).
set_log(WATCH, age=selfupdate.HEALTH_WAIT_MAX + 1000)
_ev = []
with _flip_world(3, _ev):
    _r = _update_through_gate(_ev)
_up = [i for i, e in enumerate(_ev) if e == ("update", "web")]
checks["F12: a watch log that looks old (a clock jump) while the daemon "
       "says the helper runs — the update waits for it, then runs"] = (
    _r == (True, "OK") and len(_up) == 1 and _ev.count("ask") == 4
    and _up[0] > max(i for i, e in enumerate(_ev) if e == "ask"))
# The other way: the same old log, the helper gone — no wait.
set_log(WATCH, age=selfupdate.HEALTH_WAIT_MAX + 1000)
_ev = []
with _flip_world(0, _ev):
    _r = _update_through_gate(_ev)
checks["F12, other way: the same old log and no helper — the update runs "
       "at once"] = (
    _r == (True, "OK") and ("update", "web") in _ev and not _sleeps(_ev))


# The cap: a helper the daemon says runs for ever holds every update for
# 2 x HEALTH_WAIT_MAX (C8; the helper's own watch counts only its sleeps,
# so HEALTH_WAIT_MAX + 120 s ended the hold before the helper did) and
# no longer; without an answer the cap stays HEALTH_WAIT_MAX + 120 s.
# Without it the hold is endless;
# the sleep stands in and gives up long after the cap, so a missing cap
# reads as a wait far too long, not as a hang.
class _Runaway(Exception):
    pass


def _capped(mono=None, state="runs"):
    set_log(WATCH)
    slept = []
    cap = 2 * selfupdate.HEALTH_WAIT_MAX

    def _sleep(sec):
        slept.append(sec)
        if sum(slept) > 3 * cap:
            raise _Runaway()
    kw = {"mono": mono} if mono is not None else {}
    with contextlib.redirect_stdout(io.StringIO()):
        try:
            got = selfupdate.wait_while_watching(
                _cfg(), own_name=OWN,
                run=lambda args, **k: _answer(state, args), sleep=_sleep,
                clock=lambda: 0.0, **kw)
        except (_Runaway, TypeError):
            got = None
    return got, sum(slept)


_got, _slept = _capped()
checks["F12/C8: a helper the daemon says runs for ever holds an update "
       "for 2 x HEALTH_WAIT_MAX, then lets it go"] = (
    _got == 2 * selfupdate.HEALTH_WAIT_MAX
    and _slept == 2 * selfupdate.HEALTH_WAIT_MAX)
_got, _slept = _capped(state="timeout")
checks["C8: …and where the daemon gives no answer the cap stays "
       "HEALTH_WAIT_MAX + 120 s"] = (
    _got == selfupdate.HEALTH_WAIT_MAX + 120
    and _slept == selfupdate.HEALTH_WAIT_MAX + 120)
# …and by a clock that does not jump: a sleep that takes longer than it
# says (here each one an hour) ends the hold at the first look past it.
_m = [0.0]


def _mono():
    _m[0] += 3600
    return _m[0]


_got, _slept = _capped(mono=_mono)
checks["F12: …and no longer by a clock that does not jump, where each "
       "sleep takes longer than it said"] = (
    _got is not None and _slept <= selfupdate.WATCH_POLL)

# Review of 1391caf: the cap counted per call (`began` set on each
# entry), so a helper left running held every update and every
# dependent recreate for the whole cap again. Once across calls now, for
# one watch (the same helper log), by the same monotonic clock.
_clock = [0.0]


def _held_again():
    def _adv(sec):
        _clock[0] += sec
        if _clock[0] > 100 * (selfupdate.HEALTH_WAIT_MAX + 120):
            raise _Runaway()
    with contextlib.redirect_stdout(io.StringIO()):
        try:
            return selfupdate.wait_while_watching(
                _cfg(), own_name=OWN,
                run=lambda args, **k: _answer("runs", args), sleep=_adv,
                clock=lambda: 0.0, mono=lambda: _clock[0])
        except (_Runaway, TypeError):
            return None


_CAP = 2 * selfupdate.HEALTH_WAIT_MAX
# A fresh process: nothing held yet (the rows above held by other clocks).
getattr(selfupdate, "_HELD", {}).update(log=None, since=0.0)
set_log(WATCH)
_first, _second = _held_again(), _held_again()
checks["F12 review: a helper left running holds the first update for the "
       "cap"] = _first == _CAP
checks["F12 review: …and the next one no more: the cap counts once for "
       "that watch, not per call"] = _second == 0
set_log(WATCH)
checks["F12 review, other way: a new watch (a new helper log) holds again"] = (
    _held_again() == _CAP)

# The restart-dependents button (/groups) recreates a netns sidecar
# through `recreate_dependent` without `update_container`: a rename and a
# run all the same, so it waits too (review of F9).
def _recreate_through_gate(log):
    """The real `recreate_dependent` of `vpnapp`: every call on its own
    backend in `log` (inspect fails, so it ends there)."""
    c = _UC.__new__(_UC)
    c.config = _cfg()
    c._debug = lambda *a, **k: None
    c._backend = types.SimpleNamespace(run=lambda args, **kw: (
        log.append(("dependent", list(args))) or types.SimpleNamespace(
            returncode=1, stdout="", stderr="No such object: vpnapp")))
    with contextlib.redirect_stdout(io.StringIO()):
        return c.recreate_dependent("vpnapp", "gluetun")


set_log(WATCH)
_ev = []
with _flip_world(3, _ev):
    _r = _recreate_through_gate(_ev)
_dep = [i for i, e in enumerate(_ev)
        if isinstance(e, tuple) and e[0] == "dependent"]
checks["review of F9: the restart-dependents recreate waits while the "
       "helper watches, then runs"] = (
    _r == (False, "inspect failed") and _dep and _ev.count("ask") == 4
    and _dep[0] > max(i for i, e in enumerate(_ev) if e == "ask")
    and _sleeps(_ev) == [selfupdate.__dict__.get("WATCH_POLL", 5)] * 3)
set_log(KEPT)
_ev = []
with _flip_world(3, _ev):
    _r = _recreate_through_gate(_ev)
checks["review of F9, other way: a log with the verdict — the recreate "
       "runs at once, the daemon not asked"] = (
    _r == (False, "inspect failed") and "ask" not in _ev
    and not _sleeps(_ev) and _ev and _ev[0][0] == "dependent")

import scheduler as _scheduler  # noqa: E402


def _deferred(log):
    """The real deferred pass after a self-update, on this thread: what
    it did, in order, in `log`."""
    marker = os.path.join(WDIR, "deferred.json")
    with open(marker, "w", encoding="utf-8") as f:
        json.dump({"trigger_time": __import__("datetime").datetime.now()
                   .isoformat()}, f)
    fake = types.SimpleNamespace(
        # The pass asks for maintenance mode (off here) and takes the
        # scheduler's guard against a second pass.
        config=_cfg(deferred_check_file=marker,
                    maintenance_file=os.path.join(WDIR, "maintenance.json")),
        _pass=_scheduler._OnePass(), _clock=lambda: 0.0,
        bot=types.SimpleNamespace(
            t=lambda k, **kw: k,
            broadcast=types.SimpleNamespace(
                announce=lambda text: log.append(("said", text)))),
        engine=None,
        _auto_pass_begin=lambda: None,
        _auto_pass_end=lambda p: None,
        _walk_hosts=lambda fn, **kw: log.append(("pass", kw.get("what"))))
    real = _scheduler.threading.Thread
    _scheduler.threading.Thread = lambda target, daemon=None: (
        types.SimpleNamespace(start=target))
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            _scheduler.Scheduler._resume_deferred_check(fake)
    finally:
        _scheduler.threading.Thread = real


set_log(WATCH)
_ev = []
with _flip_world(2, _ev):
    _deferred(_ev)
_pass = [i for i, e in enumerate(_ev) if e == ("pass", "Deferred check")]
checks["F9 P02: the deferred pass after a self-update waits while the "
       "helper watches, then runs"] = (
    len(_pass) == 1 and _ev.count("ask") == 3
    and _pass[0] > max(i for i, e in enumerate(_ev) if e == "ask")
    and _sleeps(_ev) == [3] + [selfupdate.__dict__.get("WATCH_POLL", 5)] * 2)
set_log(None)
_ev = []
with _flip_world(2, _ev):
    _deferred(_ev)
checks["F9 P02, other way: no helper watching — the deferred pass runs "
       "after its 3 s, as before"] = (
    _sleeps(_ev) == [3] and "ask" not in _ev
    and ("pass", "Deferred check") in _ev)

# F12: the deferred pass's marker goes only after the wait. Removed
# before it, a helper that rolled this version back during the wait left
# the version it went back to without the pass (delta audit of 3.0).
_marker = os.path.join(WDIR, "deferred.json")
_seen = []
_real_wait = selfupdate.wait_while_watching
selfupdate.wait_while_watching = lambda cfg, *a, **k: _seen.append(
    os.path.exists(_marker)) or 0
try:
    _ev = []
    with _flip_world(0, _ev):
        _deferred(_ev)
finally:
    selfupdate.wait_while_watching = _real_wait
checks["F12: the deferred pass's marker is still there while it waits "
       "for the helper"] = _seen == [True]
checks["F12: …and gone once the pass has run"] = (
    ("pass", "Deferred check") in _ev and not os.path.exists(_marker))

# ── the Web UI button inside the watch says so (P17) ─────────────────
# Without Telegram the press was a log line and `?saved=1`; Discord's
# /selfupdate in the same state answered `selfupdate_helper_watching`.
import srcslice  # noqa: E402
import textwrap  # noqa: E402
import web_ui  # noqa: E402

_post = srcslice.section(
    open(os.path.join(APP, "web_ui.py"), encoding="utf-8").read(),
    '            elif path == "/api/selfupdate":\n',
    '            elif path == "/api/note":\n',
    label="web_ui.py: the self-update button")


def _press(helper, bot=None, checker=None):
    """The real POST branch for the button. (where it sent the page,
    whether the self-update was started)."""
    if _post is None:
        return None, None
    went, started = [], []
    ns = {"self": types.SimpleNamespace(
              _send_redirect=went.append,
              _api_selfupdate=lambda: None),
          "config": _cfg(),
          "bot": bot or types.SimpleNamespace(enabled=False,
                                              backend=Daemon(helper)),
          "checker": checker or Checker(),
          "threading": types.SimpleNamespace(
              Thread=lambda target: types.SimpleNamespace(
                  start=lambda: started.append(target)))}
    code = textwrap.dedent(_post).replace("elif path", "if True or path", 1)
    with contextlib.redirect_stdout(io.StringIO()):
        exec(compile(code, "<web_ui.py>", "exec"), ns)
    return (went[0] if went else None), bool(started)


set_log(WATCH)
checks["F9 P17: the Web UI button while the helper watches starts "
       "nothing and sends the page to the hint"] = (
    _press("runs") == ("/settings?selfupdate=watching", False))
checks["F9 P17, other way: no helper watching — started, 'saved'"] = (
    _press("gone") == ("/settings?saved=1", True))
with _settling():
    _c4press = _press("gone")
checks["C4: the Web UI button while this version still watches itself "
       "starts nothing and sends the page to the hint"] = (
    _c4press == ("/settings?selfupdate=watching", False))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_settings_fields_render as _sfr  # noqa: E402


def _settings_page(query):
    cls = web_ui.create_handler(_sfr._config(), checker=None, bot=None,
                                store=None)
    h = cls.__new__(cls)
    h.path = "/settings" + query
    out = {}
    h._send_html = lambda html, status=200: out.update(html=html)
    h._render_page = lambda content, active=None: content
    h._windows_html = lambda t: ""
    h._maint_mode_html = lambda t: ""
    h._page_settings()
    return out.get("html", "")


import html as _html  # noqa: E402
_hint = _html.escape(EN("selfupdate_helper_watching"))
checks["F9 P17: Settings shows the sentence after such a press"] = (
    _hint in _settings_page("?selfupdate=watching"))
checks["…and not otherwise"] = (
    _hint not in _settings_page("?saved=1")
    and _hint not in _settings_page("?selfupdate=other"))

# C1: `<n>_old` beside a running `<n>` (a refused self-update must not be
# a log line and "saved" with Telegram off, as the helper case before it).
class OldChecker:
    def _own_container_name(self):
        return "ds_old"


def _beside_bot(base_running):
    def run(args, timeout=None, **kw):
        if args[-1] != "ds":
            return types.SimpleNamespace(
                returncode=1, stdout="", stderr="Error: No such object\n")
        out = "true\n" if base_running else "false\n"
        return types.SimpleNamespace(returncode=0, stdout=out, stderr="")
    return types.SimpleNamespace(
        enabled=False, backend=types.SimpleNamespace(run=run))


checks["C1: the Web UI button as ds_old beside a running ds starts "
       "nothing and sends the page to the hint"] = (
    _press("gone", _beside_bot(True), OldChecker())
    == ("/settings?selfupdate=beside", False))
checks["C1, other way: ds_old with no ds running — started, 'saved'"] = (
    _press("gone", _beside_bot(False), OldChecker())
    == ("/settings?saved=1", True))

def _beside_page(query):
    import selfrestart
    missing = object()
    saved = getattr(selfrestart, "selfupdate_beside_name", missing)
    selfrestart.selfupdate_beside_name = lambda b, c: "ds_old"
    try:
        return _settings_page(query)
    finally:
        if saved is missing:
            del selfrestart.selfupdate_beside_name
        else:
            selfrestart.selfupdate_beside_name = saved


checks["C1: Settings shows the sentence after such a press"] = (
    "ds_old" in _beside_page("?selfupdate=beside")
    and _html.escape(EN("selfupdate_beside_running", old="ds_old",
                        name="ds")) in _beside_page("?selfupdate=beside"))
checks["C1: …and not otherwise"] = (
    _html.escape(EN("selfupdate_beside_running", old="ds_old",
                    name="ds")) not in _beside_page("?saved=1"))

shutil.rmtree(WDIR, ignore_errors=True)

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
