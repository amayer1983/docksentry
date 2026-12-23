#!/usr/bin/env python3
"""/selfupdate and the Web UI button are one door, and never go backwards
by accident (beta.3, C10).

Before: `/selfupdate`, `latest`, `stable` and the button (Telegram on)
swapped onto whatever the tag held, also onto an OLDER release (a 2.19.x
hotfix tagged after 3.0.0: "New image found", measured); the button with
Telegram off ran the automatic check instead, which differs in four
things (backwards, refused image, MIN_IMAGE_AGE_DAYS, who is told).

One table runs through every door: Telegram, Discord, the Web button with
Telegram on, the Web button with Telegram off (the real `_api_selfupdate`
cut out of web_ui.py). Each row says what must happen on all four.
Written so that the old code ends in FAIL lines, not a traceback.
"""
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import threading
import types

APP = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, APP)
sys.path.insert(0, os.path.dirname(__file__))

import changelog  # noqa: E402
import channels  # noqa: E402
import selfupdate  # noqa: E402
import srcslice  # noqa: E402
import telegram_bot  # noqa: E402
import version as _version  # noqa: E402
from i18n import get_translator  # noqa: E402
from update_checker import UpdateChecker as _UC  # noqa: E402

checks = {}
EN = get_translator("en")
WDIR = tempfile.mkdtemp(prefix="ds-onedoor-")
OWN = "ds"
RUNNING_ID = "sha256:" + "01" * 32
NEWER_ID = "sha256:" + "ab" * 32

#: What the daemon answers about the image the pull brings.
PULLED = {"id": NEWER_ID, "label": "3.0.0", "created": "2026-12-02T00:00:00Z",
          "pull_rc": 0}
#: The changelog `previous` reads.
CHANGELOG = ("## [3.0.0] - 2026-12-20\n\n## [2.19.4] - 2026-11-01\n\n"
             "## [2.19.3] - 2026-10-01\n")


def _cfg(**kw):
    base = dict(
        language="en", data_dir=WDIR, docker_stop_timeout=60,
        selfupdate_helper_log=os.path.join(WDIR, "helper.log"),
        selfupdate_marker_file=os.path.join(WDIR, "marker.json"),
        selfupdate_rollback_file=os.path.join(WDIR, "rolled_back.json"),
        selfupdate_refused_file=os.path.join(WDIR, "refused.json"),
        restart_request_file=os.path.join(WDIR, "restart.json"),
        history_file=os.path.join(WDIR, "history.json"),
        deferred_check_file=os.devnull, min_image_age_days=0)
    base.update(kw)
    return types.SimpleNamespace(**base)


class Engine:
    def __init__(self):
        self._update_lock = threading.Lock()
        self._queued_selfupdate = None
        self._swap_in_flight = False
        self.selfupdate_ctx = None

    def kick_drain(self):
        pass

    def kick_cleanup(self):
        pass

    def drop_queue_for_swap(self, key=None):
        pass


def _inspect_self():
    return {"Name": f"/{OWN}", "Image": RUNNING_ID, "Id": "cid",
            "Created": "2026-11-29T00:00:00Z",
            "Config": {"Image": "repo/ds:latest", "Env": [], "Labels": {},
                       "Healthcheck": None,
                       "Entrypoint": ["python3", "/app/main.py"],
                       "Cmd": None},
            "HostConfig": {}, "Mounts": []}


@contextlib.contextmanager
def world(running_version="3.0.0-beta.2", **over):
    """The daemon and the code around `selfupdate.run`: pulls work and
    bring PULLED, the swap is recorded instead of done."""
    calls, swapped = [], []

    def run(args, **kw):
        a = list(args)
        calls.append(a)
        if a[:2] == ["docker", "pull"]:
            return types.SimpleNamespace(
                returncode=PULLED["pull_rc"], stdout="",
                stderr="Error response from daemon: pull failed"
                if PULLED["pull_rc"] else "")
        if a[:3] == ["docker", "inspect", "--format"] and "{{.Id}}" in a[3]:
            return types.SimpleNamespace(
                returncode=0, stdout=f"{PULLED['id']}||{PULLED['created']}",
                stderr="")
        if a[:2] == ["docker", "inspect"] or a[:3] == ["docker", "image",
                                                      "inspect"]:
            return types.SimpleNamespace(returncode=1, stdout="",
                                         stderr="No such object")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    def swap(ctx, config, name, image, reply_to=None):
        swapped.append(image)
        ctx._swap_in_flight = True

    saved = (selfupdate.subprocess.run, selfupdate.swap,
             selfupdate.save_history, _UC.__dict__["inspect_self"],
             _UC.__dict__["image_version_label"], changelog.fetch,
             _version.VERSION)
    selfupdate.subprocess.run = run
    selfupdate.swap = swap
    selfupdate.save_history = lambda *a, **k: None
    _UC.inspect_self = staticmethod(lambda *a, **k: _inspect_self())
    _UC.image_version_label = staticmethod(lambda *a, **k: PULLED["label"])
    changelog.fetch = lambda *a, **k: (True, CHANGELOG)
    _version.VERSION = running_version
    try:
        yield calls, swapped
    finally:
        (selfupdate.subprocess.run, selfupdate.swap, selfupdate.save_history,
         _UC.inspect_self, _UC.image_version_label, changelog.fetch,
         _version.VERSION) = saved


# ── the four doors ───────────────────────────────────────────────────
_API = srcslice.section(
    open(os.path.join(APP, "web_ui.py"), encoding="utf-8").read(),
    "        def _api_selfupdate(self):\n",
    "        def _api_bulk(self, action, keys):\n",
    label="web_ui.py: _api_selfupdate")


def _tg_answers(bot):
    """main.py's predicate. A tree that has not got it yet falls back to
    the old one, so that it ends in FAIL lines, not an AttributeError."""
    fn = getattr(channels, "telegram_answers", None)
    return fn(bot) if fn else bot.enabled


def _web_press(bot):
    """The real `_api_selfupdate`, cut out of web_ui.py."""
    if _API is None:
        return
    ns = {"bot": bot}
    exec(compile(textwrap.dedent(_API), "<web_ui.py>", "exec"), ns)
    ns["_api_selfupdate"](types.SimpleNamespace())


def door(name, target=None, config=None):
    """Press `name` once. {swapped, replies, events, log, ctx}."""
    cfg = config or _cfg()
    switched_off = name == "web, telegram switched off"
    if switched_off:
        # Token and chat id are set, the switch on the Connections page
        # is off: `enabled` is true, `send_message` answers nowhere.
        cfg = _cfg(bot_token="123:abc", chat_id="42",
                   channel_telegram_enabled=False)
    engine = Engine()
    events, replies = [], []
    ctx = selfupdate.Context(engine, cfg, lambda text, skip=(): events.append(
        text))
    engine.selfupdate_ctx = ctx
    out = io.StringIO()
    result = {"error": ""}
    fake_bot = types.SimpleNamespace(
        enabled=(name != "web, telegram off"), config=cfg,
        send_message=(lambda text, **kw: None) if switched_off
        else (lambda text, **kw: replies.append(text)),
        broadcast=types.SimpleNamespace(
            tell=lambda text, skip=(): events.append(text)),
        t=lambda k, **kw: EN(k, **kw))
    fake_bot._selfupdate_ctx = lambda: ctx
    ctx.mirror_to_log = (                               # as main.py wires it
        lambda: not _tg_answers(fake_bot))
    fake_bot._handle_selfupdate = (
        lambda target=None, reply_to=None:
        telegram_bot.TelegramBot._handle_selfupdate(
            fake_bot, target, reply_to=reply_to))
    with world(**{}) as (calls, swapped):
        result["calls"], result["swapped"] = calls, swapped
        with contextlib.redirect_stdout(out):
            try:
                if name in ("telegram", "web, telegram on"):
                    if name == "telegram":
                        fake_bot._handle_selfupdate(target)
                    else:
                        _web_press(fake_bot)
                elif name == "discord":
                    selfupdate.start(ctx, target, reply=replies.append)
                else:
                    _web_press(fake_bot)
            except BaseException as e:                       # noqa: BLE001
                result["error"] = f"{type(e).__name__}: {e}"
    result.update(replies=replies, events=events, log=out.getvalue(),
                  ctx=ctx)
    return result


def say(key):
    """The text of `key` up to its first placeholder."""
    return EN(key).split("{")[0]


def told(r, key):
    return any(say(key) in t for t in r["replies"] + r["events"])


DOORS = ("telegram", "discord", "web, telegram on", "web, telegram off",
         "web, telegram switched off")


def table(what, target, want_swap, want_key, not_key=(), set_up=None):
    """One row through every door."""
    for d in DOORS:
        if set_up:
            set_up()
        # The web press has no target: the button is a plain press.
        if d.startswith("web") and target not in (None,):
            continue
        r = door(d, target)
        ok = (not r["error"]
              and bool(r["swapped"]) is want_swap
              and (want_key is None or told(r, want_key))
              and not any(told(r, k) for k in not_key))
        checks[f"{d}: {what}"] = ok
        if not ok:
            print(f"      → {d}: error={r['error']!r} swapped={r['swapped']} "
                  f"replies={r['replies']} events={r['events']}")


def newer():
    PULLED.update(id=NEWER_ID, label="3.0.0", pull_rc=0)


def older():
    PULLED.update(id=NEWER_ID, label="2.19.4", pull_rc=0)


# newer: swapped as before
newer()
table("a newer image is taken ('New image found')", None, True,
      "selfupdate_found", not_key=("selfupdate_not_backwards",
                                   "selfupdate_going_back"))
# same image: nothing happens
PULLED.update(id=RUNNING_ID, label="3.0.0-beta.2", pull_rc=0)
table("the same image is 'up to date'", None, False, "selfupdate_up_to_date")
# older, plain press / latest / stable: no swap, a sentence with the way back
older()
table("an older image behind the tag: no swap, says why", None, False,
      "selfupdate_not_backwards", not_key=("selfupdate_found",))
for _t in ("latest", "stable"):
    older()
    table(f"`{_t}` is not a version: an older image is not taken", _t, False,
          "selfupdate_not_backwards", not_key=("selfupdate_found",))
# older by an explicit version / previous: swaps and says BACK
older()
table("an older version asked for by number swaps and says it goes back",
      "2.19.4", True, "selfupdate_going_back",
      not_key=("selfupdate_found", "selfupdate_not_backwards"))
table("`previous` is asked for: swaps and says it goes back", "previous",
      True, "selfupdate_going_back", not_key=("selfupdate_found",))
PULLED.update(id=NEWER_ID, label="3.0.0-beta.1", pull_rc=0)
table("an older beta by number swaps and says it goes back",
      "3.0.0-beta.1", True, "selfupdate_going_back",
      not_key=("selfupdate_found",))
# no version label on the image: taken as before
PULLED.update(id=NEWER_ID, label="", pull_rc=0)
table("an image without a version label is taken as before", None, True,
      "selfupdate_found")
# a version label that could not be read (the daemon gave no answer) is
# not an image without one: nothing is swapped onto it unasked, and it is
# said; a version named by hand is a step on purpose and goes on.
try:
    from update_checker import UnreadableLabel as _Unreadable
except ImportError:                  # an old tree: rows end in FAIL lines
    _Unreadable = str
PULLED.update(id=NEWER_ID, label=_Unreadable(), pull_rc=0)
table("an image whose label could not be read is not swapped onto unasked, "
      "and it is said", None, False, "selfupdate_label_unreadable",
      not_key=("selfupdate_found",))
for _t in ("latest", "stable"):
    table(f"`{_t}` with a label that could not be read: no swap, said", _t,
          False, "selfupdate_label_unreadable", not_key=("selfupdate_found",))
table("a version named by hand goes on though the label could not be read",
      "3.0.0", True, "selfupdate_found",
      not_key=("selfupdate_label_unreadable",))
# pull failed
PULLED.update(id=NEWER_ID, label="3.0.0", pull_rc=1)
table("a pull that failed is said, no swap", None, False,
      "selfupdate_failed_pull")
newer()


# refused image: run() has no such gate, a press takes it again
def _refuse():
    with open(os.path.join(WDIR, "refused.json"), "w") as f:
        json.dump({"image_id": NEWER_ID, "version": "3.0.1", "ts": 1}, f)


table("an image a rollback left out is taken again by a press", None, True,
      "selfupdate_found", set_up=_refuse)
if os.path.exists(os.path.join(WDIR, "refused.json")):
    os.unlink(os.path.join(WDIR, "refused.json"))

# busy: queued, never lost, nothing pulled
for _d in DOORS:
    _cfg_busy = _cfg()
    _engine = Engine()
    _ev = []
    _ctx = selfupdate.Context(_engine, _cfg_busy,
                              lambda text, skip=(): _ev.append(text))
    _engine._update_lock.acquire()
    _bot = types.SimpleNamespace(
        enabled=(_d != "web, telegram off"), config=_cfg_busy,
        send_message=lambda text, **kw: _ev.append(text),
        broadcast=types.SimpleNamespace(
            tell=lambda text, skip=(): _ev.append(text)))
    _bot._selfupdate_ctx = lambda: _ctx
    _ctx.mirror_to_log = lambda: not _tg_answers(_bot)  # main.py
    _bot._handle_selfupdate = (
        lambda target=None, reply_to=None:
        telegram_bot.TelegramBot._handle_selfupdate(_bot, target,
                                                    reply_to=reply_to))
    _out = io.StringIO()
    with world() as (_calls, _sw), contextlib.redirect_stdout(_out):
        try:
            if _d == "discord":
                selfupdate.start(_ctx, None, reply=_ev.append)
            elif _d == "telegram":
                _bot._handle_selfupdate()
            else:
                _web_press(_bot)
            _err = ""
        except BaseException as e:                           # noqa: BLE001
            _err = str(e)
    checks[f"{_d}: a press while updates run is queued, not lost"] = (
        not _err and _engine._queued_selfupdate is not None
        and not any(c[:2] == ["docker", "pull"] for c in _calls)
        and any(say("selfupdate_queued") in t for t in _ev))

# Web, Telegram off, pressed while updates run: after the hand-over the
# answers of the queued run are in the log too (the queue keeps only the
# target; the run happens in the shared context, long after the press).
_cfg_q = _cfg()
_engine_q = Engine()
_ev_q = []
_ctx_q = selfupdate.Context(_engine_q, _cfg_q,
                            lambda text, skip=(): _ev_q.append(text))
_engine_q.selfupdate_ctx = _ctx_q
_bot_q = types.SimpleNamespace(
    enabled=False, config=_cfg_q, send_message=lambda text, **kw: None,
    broadcast=types.SimpleNamespace(
        tell=lambda text, skip=(): _ev_q.append(text)),
    t=lambda k, **kw: EN(k, **kw))
_bot_q._selfupdate_ctx = lambda: _ctx_q
_ctx_q.mirror_to_log = lambda: not _tg_answers(_bot_q)  # main.py
_engine_q._update_lock.acquire()
_out_q = io.StringIO()
PULLED["id"] = RUNNING_ID
with world() as (_calls_q, _sw_q), contextlib.redirect_stdout(_out_q):
    _web_press(_bot_q)
    _engine_q._update_lock.release()
    selfupdate.run_queued(_engine_q.selfupdate_ctx)
_log_q = _out_q.getvalue()
checks["web, telegram off, queued: 'queued' is in the log"] = (
    say("selfupdate_queued") in _log_q)
checks["web, telegram off, queued: the run after the hand-over is in the "
       "log (starting, checking, the verdict)"] = (
    say("selfupdate_dequeued") in _log_q
    and say("selfupdate_checking") in _log_q
    and say("selfupdate_up_to_date") in _log_q)
newer()

# Web, Telegram off: every answer is in the log, and reached the channels
newer()
_r = door("web, telegram off")
checks["web, telegram off: the answers are printed to the log"] = (
    not _r["error"] and "New image found" in _r["log"])
checks["web, telegram off: …and went to the channels that are on"] = any(
    say("selfupdate_found") in t for t in _r["events"])
older()
_r = door("web, telegram off")
checks["web, telegram off: the 'not backwards' answer is in the log too"] = (
    "Nothing changed" in _r["log"] and "compose:" in _r["log"])
checks["web, telegram off: …and names the compose tag, no chat command"] = (
    any("compose: `image: repo/ds:2.19.4`" in t for t in _r["events"]))
# Telegram configured but switched off on the Connections page: the same
# as no Telegram, the log has every answer (the press went nowhere before).
newer()
_r = door("web, telegram switched off")
checks["web, telegram switched off: the answers are printed to the log"] = (
    not _r["error"] and "New image found" in _r["log"])
older()
_r = door("web, telegram switched off")
checks["web, telegram switched off: the 'not backwards' answer is in the "
       "log, once, naming the compose tag only"] = (
    "Nothing changed" in _r["log"] and "compose:" in _r["log"]
    and "NOT applied" not in _r["log"] and "in Telegram or Discord"
    not in _r["log"])
checks["no chat channel: the log never offers /selfupdate"] = (
    "/selfupdate" not in door("web, telegram off")["log"])
def _nb(cfg):
    try:
        return selfupdate.not_backwards_line("repo/ds:latest", "2.19.4", cfg)
    except TypeError:               # a tree without the config argument
        return ""


checks["not_backwards_line without a chat command names the tag only"] = (
    "the image tag :2.19.4" in _nb(_cfg())
    and "/selfupdate" not in _nb(_cfg())
    and "/selfupdate 2.19.4" in _nb(_cfg(bot_token="t", chat_id="1")))
_chat = _cfg(bot_token="t", chat_id="1")
_r = door("telegram", None, config=_chat)
checks["with a chat command the way back is `/selfupdate X.Y.Z`"] = any(
    "`/selfupdate 2.19.4`" in t for t in _r["replies"] + _r["events"])
newer()

# MIN_IMAGE_AGE_DAYS holds no manual door back
from datetime import datetime, timezone  # noqa: E402
PULLED["created"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00Z")
for _d in DOORS:
    _r = door(_d, None, config=_cfg(min_image_age_days=30))
    checks[f"{_d}: MIN_IMAGE_AGE_DAYS holds a press back not at all"] = (
        not _r["error"] and bool(_r["swapped"]))
PULLED["created"] = "2026-12-02T00:00:00Z"

# ── the Web door: no check_selfupdate_auto, no `asked` ───────────────
checks["web_ui.py: the button no longer runs the automatic check"] = (
    _API is not None and "check_selfupdate_auto" not in _API
    and "asked" not in _API)
import inspect  # noqa: E402
checks["check_selfupdate_auto takes no `asked`"] = (
    "asked" not in inspect.signature(
        telegram_bot.TelegramBot.check_selfupdate_auto).parameters
    and "asked" not in inspect.signature(
        telegram_bot.TelegramBot._check_selfupdate_auto_locked).parameters)

# ── resolve_target ───────────────────────────────────────────────────
ctx_t = types.SimpleNamespace(t=lambda k, **kw: f"<{k}>")


def rt(image, target):
    try:
        with world():
            return selfupdate.resolve_target(ctx_t, image, target)
    except BaseException as e:                               # noqa: BLE001
        return (f"{type(e).__name__}", None)


for _img, _tgt, _want in (
        ("localhost:5000/docksentry", "latest", "localhost:5000/docksentry:latest"),
        ("localhost:5000/docksentry:3.0.0", "stable",
         "localhost:5000/docksentry:stable"),
        ("localhost:5000/ds:latest", "2.19.4", "localhost:5000/ds:2.19.4"),
        ("repo/ds@sha256:" + "ab" * 32, "latest", "repo/ds:latest"),
        ("repo/ds:3.0.0@sha256:" + "ab" * 32, "2.19.4", "repo/ds:2.19.4"),
        ("repo/ds:latest", "3.0.0-beta.1", "repo/ds:3.0.0-beta.1"),
        ("repo/ds:latest", "3.0.0-beta.12", "repo/ds:3.0.0-beta.12"),
        ("repo/ds", "latest", "repo/ds:latest"),
        ("ghcr.io/amayer1983/docksentry:latest", "previous",
         "ghcr.io/amayer1983/docksentry:2.19.4")):
    _got = rt(_img, _tgt)[0]
    checks[f"resolve_target({_img!r}, {_tgt!r}) = {_want}"] = _got == _want
    if _got != _want:
        print(f"      → {_got!r}")
for _bad in ("2.19", "3.0.0-rc.1", "3.0.0-beta", "3.0.0-beta.x", "v3.0.0",
             "3.0.0-beta.1.2", "3.0.0-beta.1; rm", "../x"):
    _got, _err = rt("repo/ds:latest", _bad)
    checks[f"resolve_target refuses {_bad!r}"] = _got is None and bool(_err)
checks["resolve_target: no target stays the running image"] = rt(
    "localhost:5000/ds:3.0.0", None)[0] == "localhost:5000/ds:3.0.0"

# ── the wording ──────────────────────────────────────────────────────
_wb = getattr(selfupdate, "way_back", None)
checks["way_back: chat -> the command, none -> compose, beta -> command"] = (
    _wb is not None
    and _wb(_cfg(bot_token="t", chat_id="1"), "repo/ds:latest", "2.19.4")
    == "`/selfupdate 2.19.4`"
    and _wb(_cfg(), "repo/ds:latest", "2.19.4")
    == "compose: `image: repo/ds:2.19.4`"
    and _wb(_cfg(discord_bot_token="t", discord_app_id="1"),
            "repo/ds:latest", "3.0.0-beta.1") == "`/selfupdate 3.0.0-beta.1`"
    and _wb(_cfg(bot_token="t", chat_id="1",
                 channel_telegram_enabled=False), "localhost:5000/ds:x",
            "2.19.4") == "compose: `image: localhost:5000/ds:2.19.4`")
checks["way_back: a switched-off Discord bot is no chat command"] = (
    _wb is not None and _wb(_cfg(discord_bot_token="t", discord_app_id="1",
                                 channel_discordbot_enabled=False),
                            "repo/ds:latest", "2.19.4")
    == "compose: `image: repo/ds:2.19.4`"
    and _wb(_cfg(discord_bot_token="t"), "repo/ds:latest", "2.19.4")
    == "compose: `image: repo/ds:2.19.4`"
    and _wb(_cfg(bot_token="t"), "repo/ds:latest", "2.19.4")
    == "compose: `image: repo/ds:2.19.4`")
checks["not_backwards_line names /selfupdate for a beta too"] = (
    "/selfupdate 3.0.0-beta.1" in selfupdate.not_backwards_line(
        "repo/ds:latest", "3.0.0-beta.1"))

# the refusal is an answer to whoever asked, never an event for everybody
older()
for _d in ("telegram", "discord"):
    _r = door(_d)
    checks[f"{_d}: the 'not backwards' sentence goes to whoever asked, "
           f"not to every channel"] = (
        told({"replies": _r["replies"], "events": []},
             "selfupdate_not_backwards")
        and not told({"replies": [], "events": _r["events"]},
                     "selfupdate_not_backwards"))
older()
_r = door("telegram", "2.19.4")
checks["telegram: 'going back' is announced to every channel"] = told(
    {"replies": [], "events": _r["events"]}, "selfupdate_going_back")
newer()

# three new texts, sixteen languages, the placeholders the code fills
import glob  # noqa: E402
_langs = {os.path.basename(f)[:-5]: json.load(open(f, encoding="utf-8"))
          for f in glob.glob(os.path.join(APP, "lang", "*.json"))}
_need = {"selfupdate_not_backwards": ("{image}", "{older}", "{running}",
                                      "{back}"),
         "selfupdate_going_back": ("{old}", "{new}"),
         "whatsnew_older_again": ("{old}", "{new}")}
checks["sixteen languages carry the three new texts with their "
       "placeholders"] = len(_langs) == 16 and all(
    all(p in d.get(k, "") for p in ph) for d in _langs.values()
    for k, ph in _need.items())


# ── main.py's own wiring of the log copy ─────────────────────────────
# The doors above set `mirror_to_log` themselves. What main.py puts on
# the one shared context was held by a search for the line in its
# source, and a line that is commented out still matches. Driven now:
# the real `main.main()` (daemon and front ends stood in, the definitions
# of test_selfupdate_one_instance.py), then the context it built answers.
def wired_context():
    """`(what the log gets with Telegram off, …with Telegram on, error)`
    for one answer through the context main.py built."""
    P = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "test_selfupdate_one_instance.py")
    src = open(P, encoding="utf-8").read().split(
        "# ── I am ds_old, ds runs: I step down")[0]
    g = {"__name__": "one_instance_defs", "__file__": P}
    with contextlib.redirect_stdout(io.StringIO()):
        exec(compile(src, P, "exec"), g)
    made = []
    real = selfupdate.Context

    class Recorded(real):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            made.append(self)
    selfupdate.Context = Recorded
    try:
        r = g["start"]("ds", full=True)
    finally:
        selfupdate.Context = real
    if r["error"] or len(made) != 1:
        return None, None, r["error"] or f"{len(made)} contexts"
    ctx = made[0]

    def said():
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ctx.send_message("an answer of the self-update")
            ctx.tell("an event of the self-update")
        return buf.getvalue()
    off = said()
    # The bot main.py asks about, switched on.
    bots = [c.cell_contents for c in (getattr(
        ctx.mirror_to_log, "__closure__", None) or ())
        if isinstance(c.cell_contents, g["Bot"])]
    for b in bots:
        b.enabled = True
        b.config = types.SimpleNamespace(channel_telegram_enabled=True)
    on = said() if bots else None
    return off, on, None


_off, _on, _err = wired_context()
if _err:
    print(f"      → the start for main.py's wiring: {_err}")
checks["main.py: the context it builds prints every answer and event "
       "where Telegram is off"] = (
    _err is None and "an answer of the self-update" in (_off or "")
    and "an event of the self-update" in (_off or ""))
checks["main.py: …and not where Telegram takes them"] = (
    _err is None and _on == "")

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
for k in bad:
    print(f"  FAIL  {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
