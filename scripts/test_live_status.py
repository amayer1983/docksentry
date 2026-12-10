#!/usr/bin/env python3
"""A batch of updates is one Telegram message that runs along (UX1).

"Update all", the queue drain and the scheduled batch used to say each
step in a message of its own: a start, for a drained entry "Updating
`x`…" and its result, an "all done", the result list at the end. My
decision of 22.11.2026 after the live test ("vibriert dauernd das
Handy"): the start is one message, and it notifies; the progress is an
edit of that message, which makes no sound; the end is a short closing
message, which notifies. A failure is said at once, in a message that
notifies. An edit that does not land (the message is gone, too old,
Telegram answers 429) puts the status in a new message, without a sound,
and the next step edits that one. The other channels keep their card
per container and the closing line.

Driven here on a real `TelegramBot` with its real `send_message` and
`edit_message_text`, a real `UpdateEngine`, the real batch, `run_keys`,
queue and drainer, the real broadcast seam, `handle_autoupdates` and a
real pending file. Stand-ins replace the environment only: Telegram's
HTTP API (`api_call` records what it is asked and answers like
Telegram, or refuses as a scenario says), a checker per host whose
`update_container` records which status text the chat showed at that
moment, and the notifier plugins (a recorder).

Since UX6 a status about one host of several names it in its headings
and leaves `@host` off its lines, and one over several groups its lines
under each host; the registry here is always "several hosts", so the
expectations below have that shape (scripts/test_queue_progress.py
drives the rest of UX6).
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

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

checks = {}
_OUT = sys.stdout
#: Exceptions that ended a thread (a drainer), recorded rather than
#: printed: a thread that dies is a red line below, not a traceback.
THREAD_ERRORS = []
threading.excepthook = lambda a: THREAD_ERRORS.append(
    f"{a.thread.name if a.thread else '?'}: {a.exc_type.__name__}: "
    f"{a.exc_value}")


def attempt(fn, *a, **kw):
    """`(True, result)` or `(False, exception)`: a hook the old code
    lacks is a red line, not a traceback."""
    try:
        return True, fn(*a, **kw)
    except Exception as e:                                  # noqa: BLE001
        return False, e


# ── the world ──────────────────────────────────────────────────────────
class Telegram:
    """Telegram's HTTP API as `api_call` sees it.

    `edit_answer(n)` says what the n-th editMessageText (from 1) gets:
    "ok", "gone" (400, message to edit not found), "later" (None, as a
    429 leaves it), "same" (400, message is not modified), "parse" (400,
    can't parse entities, only while parse_mode is set) or "raise"."""

    def __init__(self, edit_answer=None, ids=True):
        self.calls = []             # (method, data, kwargs)
        self.lock = threading.Lock()
        self.edit_answer = edit_answer or (lambda n: "ok")
        self.ids = ids
        self.next_id = 100
        self.edits = 0

    def __call__(self, method, data=None, **kw):
        data = dict(data or {})
        with self.lock:
            self.calls.append((method, data, kw))
            if method == "sendMessage":
                self.next_id += 1
                if not self.ids:
                    return {"ok": True, "result": {}}
                return {"ok": True, "result": {"message_id": self.next_id}}
            if method == "editMessageText":
                self.edits += 1
                how = self.edit_answer(self.edits)
                if how == "raise":
                    raise RuntimeError("edit exploded")
                if how == "later":
                    return None
                if how == "gone":
                    return {"ok": False, "error_code": 400,
                            "description": "Bad Request: message to edit "
                                           "not found"}
                if how == "same":
                    return {"ok": False, "error_code": 400,
                            "description": "Bad Request: message is not "
                                           "modified"}
                if how == "parse" and "parse_mode" in data:
                    return {"ok": False, "error_code": 400,
                            "description": "Bad Request: can't parse "
                                           "entities"}
                return {"ok": True, "result": {}}
            return {"ok": True, "result": {}}

    def sends(self):
        with self.lock:
            return [(d, kw) for m, d, kw in self.calls if m == "sendMessage"]

    def loud(self):
        """The texts of the messages that notify."""
        return [d.get("text", "") for d, _kw in self.sends()
                if d.get("disable_notification") != "true"]

    def silent(self):
        return [d for d, _kw in self.sends()
                if d.get("disable_notification") == "true"]

    def edit_calls(self):
        with self.lock:
            return [(d, kw) for m, d, kw in self.calls
                    if m == "editMessageText"]

    def landed_edits(self):
        """The texts of the edits answered ok, in order."""
        out, n = [], 0
        with self.lock:
            calls = list(self.calls)
        for m, d, _kw in calls:
            if m != "editMessageText":
                continue
            n += 1
            how = self.edit_answer(n)
            if how == "ok" or (how == "parse" and "parse_mode" not in d):
                out.append(d.get("text", ""))
        return out

    def showing(self):
        """What the status message shows now: the last landed edit or
        the last message sent, whichever came later."""
        last = ""
        n = 0
        with self.lock:
            calls = list(self.calls)
        for m, d, _kw in calls:
            if m == "sendMessage":
                last = d.get("text", "")
            elif m == "editMessageText":
                n += 1
                how = self.edit_answer(n)
                if how == "ok" or (how == "parse" and "parse_mode" not in d):
                    last = d.get("text", "")
        return last


class Plugins:
    """The notifier plugins (Discord, webhook, …) behind the seam."""

    def __init__(self):
        self.cards = []
        self.texts = []

    def has_channels(self):
        return True

    def send_update_result(self, name, image, success, detail,
                           source_url=""):
        self.cards.append((name, success))

    def send_message(self, text, skip=(), urgent=False):
        self.texts.append(text)


class Checker:
    """One host's checker: the environment, nothing that decides."""

    def __init__(self, host, world):
        self.host = host
        self.world = world
        self.backend = types.SimpleNamespace(name=host)

    def netns_target_name(self, name):
        return None

    def _get_pinned(self):
        return []

    def get_container_labels(self, name):
        return {}

    @staticmethod
    def label_bool(labels, key):
        return None

    def update_container(self, name, image, **kw):
        tg = self.world.telegram
        self.world.seen[(self.host, name)] = (
            tg.showing() if tg is not None else "")
        self.world.loud_at[(self.host, name)] = (
            tg.loud() if tg is not None else [])
        self.world.order.append((self.host, name))
        fail = self.world.fail.get(name)
        if fail:
            return False, fail
        return True, self.world.msg.get(name, "updated")

    def cleanup_images(self):
        return True, "pruned"

    def get_disk_usage(self):
        return (10, 90, 100)

    def get_image_created(self, *a, **k):
        return None


class Host:
    def __init__(self, name, checker):
        self.name = name
        self.is_local = name == "local"
        self.checker = checker
        self.store = None
        self.backend = checker.backend


class Registry:
    is_multi = True

    def __init__(self, hosts):
        self._hosts = hosts

    def __iter__(self):
        return iter(self._hosts)

    def __len__(self):
        return len(self._hosts)

    def get(self, name):
        for h in self._hosts:
            if h.name == name:
                return h
        return None

    @property
    def names(self):
        return [h.name for h in self._hosts]

    @property
    def local(self):
        return self.get("local")


class World:
    def __init__(self):
        self.telegram = None
        self.seen = {}              # (host, name) → status text at its update
        #: (host, name) → the messages that notified before its update.
        #: `seen` cannot tell an alert from the edit that shows the same
        #: line, so a failure held back to the end passed through it.
        self.loud_at = {}
        self.order = []
        self.fail = {}
        self.msg = {}


def build(pending, *, edit_answer=None, ids=True, label="", env=None):
    """A real bot on a real engine, registry, seam and pending file."""
    from config import Config
    from container_store import ContainerStore
    from update_engine import UpdateEngine
    from telegram_bot import TelegramBot
    from broadcast import Broadcast
    tmp = tempfile.mkdtemp(prefix="ux1-")
    saved = dict(os.environ)
    os.environ.update({"DATA_DIR": tmp, "BOT_TOKEN": "123:abc",
                       "CHAT_ID": "4242", "LANGUAGE": "en"})
    os.environ.update(env or {})
    try:
        config = Config.from_env()
    finally:
        os.environ.clear()
        os.environ.update(saved)
    config.language = "en"
    config.bot_label = label
    config.disk_warn_auto_cleanup = False
    store = ContainerStore(config)
    world = World()
    hosts = sorted({h for h, _n in pending} | {"local"},
                   key=lambda h: (h != "local", h))
    reg = Registry([Host(h, Checker(h, world)) for h in hosts])
    eng = UpdateEngine(config, store, hosts=reg, sleep=lambda s: None)
    eng._clock = lambda: 1000.0
    eng._enrich_with_source_url = lambda us: None
    bot = TelegramBot(config, store, eng, hosts=reg)
    bot._enrich_with_source_url = lambda us: None
    tg = Telegram(edit_answer=edit_answer, ids=ids)
    world.telegram = tg
    bot.api_call = tg
    plugins = Plugins()
    bot.notifier = plugins
    seam = Broadcast(telegram=bot, notifier=plugins, log=lambda *a: None)
    bot.broadcast = seam
    eng.broadcast = seam
    with open(config.pending_file, "w", encoding="utf-8") as fh:
        json.dump([{"name": n, "image": f"{n}:2", "host": h}
                   for h, n in pending], fh)
    return bot, eng, world, tg, plugins, reg, config


def quiet(fn, *a, **kw):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a, **kw)


def join_drainers(eng, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if getattr(eng, "_drainer", None) is None and not eng._update_queue:
            return True
        time.sleep(0.02)
    return getattr(eng, "_drainer", None) is None


def label_of(host, name):
    return f"`{name}`" if host == "local" else f"`{name}` @{host}"


def pending_now(config):
    try:
        with open(config.pending_file, encoding="utf-8") as fh:
            return sorted((e.get("host"), e.get("name"))
                          for e in json.load(fh))
    except (OSError, ValueError):
        return None


NINE = ([("local", n) for n in ("web", "db", "cache", "proxy", "media",
                                "auth")]
        + [("nas", n) for n in ("web", "backup", "photos")])


def run_all(bot, reg):
    return attempt(quiet, bot.run_updates, reg.local.checker)


def grouped(pairs, line):
    """The result lines a status shows for `pairs` over several hosts
    (UX6): a line naming each host, its lines below without `@host`.
    `line(name)` is one container's line."""
    out, cur = [], None
    for h, n in pairs:
        if h != cur:
            out.append(f"🖥 `{h}`")
            cur = h
        out.append(line(n))
    return out


# ═════ 1. "Update all", nine containers on two hosts ═══════════════════
bot, eng, w, tg, pl, reg, cfg = build(NINE)
ok, err = run_all(bot, reg)
loud = tg.loud()
results = [f"✅ {label_of(h, n)}: updated" for h, n in NINE]
# Two hosts: the lines grouped under each, without @host (UX6).
shown = grouped(NINE, lambda n: f"✅ `{n}`: updated")
full = "*Update Result:*\n\n" + "\n".join(shown)
checks["'Update all' over nine containers on two hosts notifies twice: "
       "the opening and the closing line"] = ok and len(loud) == 2
checks["…the opening lists every container as waiting, 0 of 9 done"] = (
    bool(loud) and loud[0].startswith("⏳ Updating · 0/9")
    and all(f"· {label_of(h, n)}" in loud[0] for h, n in NINE))
checks["…while a container is updated the chat shows it running, with "
       "the ones before it done"] = len(w.seen) == 9 and all(
    f"⏳ {label_of(h, n)}" in w.seen[(h, n)]
    and f"Updating · {i}/9" in w.seen[(h, n)]
    and "\n".join(grouped(NINE[:i], lambda n: f"✅ `{n}`: updated"))
    in w.seen[(h, n)]
    for i, (h, n) in enumerate(NINE))
_edits = tg.edit_calls()
_first_id = tg.next_id - 1 if len(tg.sends()) == 2 else None
checks["…the progress is edits of the opening message, nothing new "
       "sent in between"] = (
    len(_edits) >= 9 and len(tg.sends()) == 2
    and all(d.get("message_id") == 101 for d, _kw in _edits))
checks["…the last edit holds the whole result, as the result message "
       "said it"] = bool(_edits) and _edits[-1][0].get("text") == full
checks["…the closing line counts the outcomes"] = (
    len(loud) == 2 and loud[1] == "*Update Result:* 9 updated")
checks["…every edit goes out once, without sleeping on a refusal"] = (
    bool(_edits) and all(kw.get("once") is True for _d, kw in _edits))
checks["…the other channels get a card per container and nothing "
       "else, as before"] = (
    sorted(pl.cards) == sorted((n, True) for _h, n in NINE)
    and pl.texts == [])
checks["…and every container ran and left the pending file"] = (
    len(w.order) == 9 and pending_now(cfg) in ([], None))

# ═════ 2. a failure is said at once ═══════════════════════════════════
bot, eng, w, tg, pl, reg, cfg = build(NINE)
w.fail["cache"] = "pull failed"
ok, err = run_all(bot, reg)
loud = tg.loud()
_fail = "❌ `cache`: pull failed"
checks["a failed container notifies at once, in a message of its own"] = (
    ok and len(loud) == 3 and loud[1] == _fail)
_fi = next((i for i, (d, _kw) in enumerate(tg.sends())
            if d.get("text") == _fail), None)
# Its own message, not the status edit that shows the same line: a
# failure held back to the end of the batch is in the status as well.
checks["…before the next container starts"] = (
    _fi is not None and _fail in w.loud_at.get(("local", "proxy"), []))
checks["…and the closing line counts it"] = (
    bool(loud) and loud[-1] == "*Update Result:* 8 updated · 1 failed")

# Measured the order: the failure message goes out after the edit that
# shows it and before the next container's update.
_calls = [(m, d.get("text", "")) for m, d, _kw in tg.calls]
_fi = next((i for i, (m, t) in enumerate(_calls)
            if m == "sendMessage" and t == _fail), None)
checks["…right after the edit that shows it"] = (
    _fi is not None and _fi > 0 and _calls[_fi - 1][0] == "editMessageText"
    and _fail in _calls[_fi - 1][1])
# The failure message is a send of the update thread too: one attempt,
# no sleeping, never held. The closing result carries the line anyway.
_fsend = [kw for d, kw in tg.sends() if d.get("text") == _fail]
checks["…in one attempt, never held for redelivery"] = (
    len(_fsend) == 1 and _fsend[0].get("once") is True)

# ═════ 2b. a failure on the last step rides on the closing message ════
# Decision 06.12.2026 (a socket proxy that failed as the only container
# gave three messages that notify: the opening, the failure on its own
# and the result right behind it). Last or only step: two.
bot, eng, w, tg, pl, reg, cfg = build([("nas", "proxy")])
w.fail["proxy"] = "stop got no answer"
ok, err = run_all(bot, reg)
loud = tg.loud()
_pl = "❌ `proxy` @nas: stop got no answer"
checks["a batch whose only container fails notifies twice: the opening "
       "and the closing message"] = ok and len(loud) == 2
checks["…the closing message carries the failure line, so the push "
       "preview names the container"] = (
    len(loud) == 2 and loud[-1].startswith("*Update Result* · `nas`: 1 failed")
    and "❌ `proxy`" in loud[-1] and "stop got no answer" in loud[-1])
checks["…and no message of its own says the line"] = not any(
    d.get("text") == _pl or (d.get("text") or "").startswith("❌")
    for d, _kw in tg.sends())
checks["…the status message shows the failure"] = any(
    "❌ `proxy`" in (d.get("text") or "") for d, _kw in tg.edit_calls())

# The last container of several fails: same, the line is not said twice.
bot, eng, w, tg, pl, reg, cfg = build([("local", "web"), ("local", "proxy")])
w.fail["proxy"] = "stop got no answer"
ok, err = run_all(bot, reg)
loud = tg.loud()
checks["the last of two containers failing notifies twice as well"] = (
    ok and len(loud) == 2 and "❌ `proxy`" in loud[-1]
    and "1 updated · 1 failed" in loud[-1])

# A failure in the middle is still said before the next one starts.
bot, eng, w, tg, pl, reg, cfg = build([("local", "proxy"), ("local", "web")])
w.fail["proxy"] = "stop got no answer"
ok, err = run_all(bot, reg)
checks["a failure that is not the last step is said before the next "
       "container runs"] = (
    ok and any("❌ `proxy`" in x
               for x in w.loud_at.get(("local", "web"), []))
    and len(tg.loud()) == 3)

# The last step fails and a tap is queued behind it: the drain goes on
# in this status message, and the line is said before the tap's update.
bot, eng, w, tg, pl, reg, cfg = build([("nas", "proxy"), ("nas", "web")])
w.fail["proxy"] = "stop got no answer"
_ck = reg.get("nas").checker
_orig_update = _ck.update_container
def _update_and_tap(name, image, **kw):
    if name == "proxy":
        eng.claim_or_queue("nas/web")
    return _orig_update(name, image, **kw)
_ck.update_container = _update_and_tap
with open(cfg.pending_file) as _fh:
    _first = json.load(_fh)[0]
ok, err = attempt(quiet, bot.run_updates, reg.local.checker,
                  updates=[_first])
join_drainers(eng)
checks["a tap queued behind a failing last step: the failure is said "
       "before the tap's update runs"] = (
    ok and any("❌ `proxy`" in x
               for x in w.loud_at.get(("nas", "web"), [])))
checks["…and nothing is said twice"] = sum(
    "❌ `proxy`" in (d.get("text") or "")
    for d, _kw in tg.sends()) == 1

# The closing message under a heading that names the host does not name it
# again on the line it carries, and the line stands on its own line.
bot, eng, w, tg, pl, reg, cfg = build([("nas", "proxy")])
w.fail["proxy"] = "stop got no answer"
ok, err = run_all(bot, reg)
loud = tg.loud()
checks["the carried line under a heading that names the host does not "
       "name it twice"] = (
    ok and len(loud) == 2
    and loud[-1].endswith("\n❌ `proxy`: stop got no answer")
    and "@nas" not in loud[-1])

# `carried` hands the lines over once, and a closing that could not settle
# leaves none behind (the result it sends lists them itself).
_bs = __import__("live_status").BatchStatus(None, t=lambda k, **kw: k, say=lambda x: None)
_bs.unsaid = ["❌ `a`: x"]
_first, _second = _bs.carried(), _bs.carried()
checks["the held lines are handed over once"] = (
    _first == "\n❌ `a`: x" and _second == "")
_bs.unsaid = ["❌ `a`: x"]
_said = []
_bs.say = _said.append
_bs.settle = lambda head, lines: False
_bs.close("head", ["✅ `b`: ok"], "summary")
checks["a closing that could not settle forgets the held lines, and "
       "says the result"] = (
    _bs.unsaid == [] and _bs.carried() == ""
    and _said == ["head\n\n✅ `b`: ok"])

# `release` says them at once, each in a message of its own.
_bs = __import__("live_status").BatchStatus(None, t=lambda k, **kw: k, say=lambda x: None)
_alerts = []
_bs.alert = _alerts.append
_bs.unsaid = ["❌ `a`: x", "❌ `b`: y"]
_bs.release()
checks["release says the held lines now, and holds nothing back"] = (
    _alerts == ["❌ `a`: x", "❌ `b`: y"] and _bs.unsaid == [])

# `release` with the host's closing line: one message, the line under it;
# not live, nothing (the closing result lists the failure); no held line,
# nothing (no closing line of its own for a host with nothing to say).
class _Sent:
    def __init__(self, live=True):
        self.sent = []
        self.live = types.SimpleNamespace(
            live=live, sender=types.SimpleNamespace(
                send_message=lambda text, **kw: self.sent.append(
                    (text, kw))))


for _live, _held, _want in ((True, ["❌ `a`: x", "❌ `b`: y"],
                             [("head\n❌ `a`: x\n❌ `b`: y",
                               {"auto": False, "once": True})]),
                            (False, ["❌ `a`: x"], []),
                            (True, [], [])):
    _bs = __import__("live_status").BatchStatus(
        None, t=lambda k, **kw: k, say=lambda x: None)
    _s = _Sent(_live)
    _bs.live, _bs.unsaid = _s.live, list(_held)
    _bs.release("head")
    checks[f"release with a closing line: live={_live}, held={len(_held)}: "
           f"{len(_want)} message"] = (_s.sent == _want and _bs.unsaid == [])

# ═════ 3. an edit that does not land ═══════════════════════════════════
bot, eng, w, tg, pl, reg, cfg = build(
    NINE, edit_answer=lambda n: "gone" if n == 3 else "ok")
ok, err = run_all(bot, reg)
sil = tg.silent()
_edits = tg.edit_calls()
checks["an edit refused because the message is gone puts the status in "
       "a new message, without a sound"] = (
    ok and len(sil) == 1 and len(_edits) > 2
    and sil[0].get("text") == _edits[2][0].get("text"))
checks["…the edits after it go to that new message"] = (
    len(_edits) > 3 and sil and all(d.get("message_id") == 102
                                    for d, _kw in _edits[3:]))
checks["…and it still notifies twice only"] = len(tg.loud()) == 2
checks["…the refused edit is not tried again without Markdown"] = (
    len(_edits) > 2 and sum(1 for d, _kw in _edits
                            if d.get("text") == _edits[2][0].get("text"))
    == 1)

bot, eng, w, tg, pl, reg, cfg = build(
    NINE, edit_answer=lambda n: "later" if n == 2 else "ok")
ok, err = run_all(bot, reg)
sil = tg.silent()
checks["an edit Telegram answers 'later' (429) is sent as a new message "
       "too, without a sound"] = (
    ok and len(sil) == 1 and len(tg.loud()) == 2
    and tg.edit_calls()[-1][0].get("message_id") == 102)

bot, eng, w, tg, pl, reg, cfg = build(
    NINE, edit_answer=lambda n: "same" if n == 2 else "ok")
ok, err = run_all(bot, reg)
checks["'message is not modified' is no failure: nothing is sent again"] = (
    ok and tg.silent() == [] and len(tg.loud()) == 2)

bot, eng, w, tg, pl, reg, cfg = build(
    NINE, edit_answer=lambda n: "parse")
ok, err = run_all(bot, reg)
_edits = tg.edit_calls()
checks["an edit Telegram cannot parse as Markdown is made again without "
       "it, and nothing is sent again"] = (
    ok and tg.silent() == [] and len(tg.loud()) == 2
    and len(_edits) >= 2 and "parse_mode" in _edits[0][0]
    and "parse_mode" not in _edits[1][0]
    and _edits[1][0].get("text") == _edits[0][0].get("text"))

bot, eng, w, tg, pl, reg, cfg = build(
    NINE, edit_answer=lambda n: "raise")
ok, err = run_all(bot, reg)
checks["an edit that raises takes no update down: all nine ran, the "
       "list is empty, the result is sent"] = (
    ok and len(w.order) == 9 and pending_now(cfg) in ([], None)
    and bool(tg.loud()) and tg.loud()[-1].startswith("*Update Result:*"))

# ═════ 3b. Telegram limits or is gone while the batch runs ═════════════
# Here the bot's real `api_call` runs, with only `urlopen` answering:
# the stand-in above returns None for "later" and never reaches the
# retry loop or the redelivery queue. Measured on 25c1c97 with this
# driver: under a 429 with retry_after 5 the update thread slept 90 s
# for three containers and nine stale status messages were held, sent
# later with a sound. Sleeps and held messages are recorded, not done.
def run_limited(how, pending=NINE, fail=()):
    """'Update all' over `pending`; the opening goes out, then Telegram
    answers every sendMessage and editMessageText with `how`: "429"
    (retry_after 5), "down" (no answer) or "parse" (a send with
    Markdown is refused as unparseable, everything else 429). Returns the world and what
    happened: the calls (method, data, timeout), the sleeps on this
    thread, the texts held for redelivery. The containers in `fail`
    fail their update."""
    import urllib.error
    import urllib.parse
    import urllib.request
    import notify_retry
    bot, eng, w, tg, pl, reg, cfg = build(pending)
    for n in fail:
        w.fail[n] = "pull failed"
    del bot.api_call                    # the real one again
    calls, slept, held, state = [], [], [], {"opened": False, "id": 200}

    def urlopen(req, timeout=None):
        method = req.full_url.rsplit("/", 1)[1]
        data = (dict(urllib.parse.parse_qsl(req.data.decode()))
                if req.data else {})
        calls.append((method, data, timeout))
        if method == "sendMessage" and not state["opened"]:
            state["opened"] = True
        elif method in ("sendMessage", "editMessageText"):
            if (how == "parse" and method == "sendMessage"
                    and "parse_mode" in data):
                raise urllib.error.HTTPError(
                    req.full_url, 400, "Bad Request", {},
                    io.BytesIO(json.dumps({
                        "ok": False, "error_code": 400,
                        "description": "Bad Request: can't parse "
                                       "entities"}).encode()))
            if how == "down":
                raise urllib.error.URLError("unreachable")
            raise urllib.error.HTTPError(
                req.full_url, 429, "Too Many Requests", {},
                io.BytesIO(json.dumps({
                    "ok": False, "error_code": 429,
                    "description": "Too Many Requests: retry after 5",
                    "parameters": {"retry_after": 5}}).encode()))
        state["id"] += 1
        body = json.dumps({"ok": True,
                           "result": {"message_id": state["id"]}}).encode()
        return _Resp(body)

    saved = (urllib.request.urlopen, time.sleep, notify_retry.remember)
    me = threading.current_thread()

    def sleep(s):
        if threading.current_thread() is me:
            slept.append(s)
        else:
            saved[1](s)

    urllib.request.urlopen = urlopen
    time.sleep = sleep
    notify_retry.remember = lambda ch, text, fn, *a, **k: held.append(text)
    try:
        ok, err = run_all(bot, reg)
    finally:
        (urllib.request.urlopen, time.sleep,
         notify_retry.remember) = saved
    return ok, w, calls, slept, held


class _Resp:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


for _how, _waits in (("429", [5.0, 5.0]), ("down", [2, 4])):
    ok, w, _calls, _slept, _held = run_limited(_how)
    _edits = [c for c in _calls if c[0] == "editMessageText"]
    _again = [c for c in _calls if c[0] == "sendMessage"
              and c[1].get("disable_notification") == "true"]
    _what = "answers 429" if _how == "429" else "cannot be reached"
    checks[f"Telegram {_what} after the opening: the status is edited "
           f"once and sent again once, then left alone"] = (
        ok and len(_edits) == 1 and len(_again) == 1)
    checks[f"…({_how}) the status sent again is one attempt of at most "
           f"15 s, like the edit"] = (
        len(_again) == 1 and len(_edits) == 1
        and _again[0][2] == 15 and _edits[0][2] == 15)
    checks[f"…({_how}) no status text is held for redelivery; the result "
           f"is, once, as before UX1"] = (
        len(_held) == 1 and _held[0].startswith("*Update Result:*\n\n"))
    checks[f"…({_how}) the update thread waits only for the result's own "
           f"retries"] = _slept == _waits
    checks[f"…({_how}) and all nine updates ran"] = len(w.order) == 9

# The same with every container failing. Measured on 8eaa3c1 with this
# driver: each failure line went out as a normal send, under the 429
# 40 s of sleeping instead of 10 and four messages held instead of one,
# under the outage 24 s instead of 6. A status that is given up says no
# failure of its own; the closing result lists them.
_FAIL3 = ("web", "db", "cache")
for _how, _waits in (("429", [5.0, 5.0]), ("down", [2, 4])):
    ok, w, _calls, _slept, _held = run_limited(_how, NINE[:3], _FAIL3)
    _lone = [c for c in _calls if c[0] == "sendMessage"
             and c[1].get("text", "").startswith("❌")]
    checks[f"…({_how}) three containers fail: no failure line of its own "
           f"once the status is given up"] = ok and _lone == []
    checks[f"…({_how}) the update thread still waits only for the "
           f"result's own retries"] = _slept == _waits
    checks[f"…({_how}) and only the result is held, with the three "
           f"failures in it"] = (
        len(_held) == 1
        and _held[0].startswith("*Update Result* · `local`:\n\n")
        and all(f"❌ `{n}`: pull failed" in _held[0] for n in _FAIL3)
        and len(w.order) == 3)

# The status sent again is refused as unparseable, and its retry without
# Markdown meets the 429: that retry is one attempt too. The closing
# result takes the same two steps and keeps its retries.
ok, w, _calls, _slept, _held = run_limited("parse")
_again = [c for c in _calls if c[0] == "sendMessage"
          and c[1].get("disable_notification") == "true"]
checks["a status sent again that Telegram cannot parse is tried once "
       "without Markdown, also without waiting"] = (
    ok and len(_again) == 2 and "parse_mode" in _again[0][1]
    and "parse_mode" not in _again[1][1] and _slept == [5.0, 5.0]
    and len(_held) == 1 and _held[0].startswith("*Update Result:*"))

# The supergroup notice goes out with the next message. A status sent
# again may never arrive and is not held, so it does not take the notice.
bot, eng, w, tg, pl, reg, cfg = build([("local", "web")])
bot._migration_notice_pending = True
bot._migrated_chat_id = "-1009"
_ok1, _r = attempt(quiet, bot.send_message, "status", silent=True,
                   once=True)
_first = [d.get("text") for d, _kw in tg.sends()]
quiet(bot.send_message, "next")
_texts = [d.get("text", "") for d, _kw in tg.sends()]
checks["a status sent again leaves the supergroup notice for the next "
       "message"] = (
    _ok1 and _first == ["status"] and len(_texts) == 3
    and "-1009" in _texts[1] and _texts[2] == "next")

# While Telegram cannot be reached, the pending notice costs one attempt
# of at most 15 s and nothing held, and it stays pending for the next
# message. Measured on dc152ce with this driver: it was a full send of
# its own, 3 attempts of 60 s, 6 s slept and held, so a message that
# triggered it waited through two send cycles and two were held.
def _notice_while_down(answers):
    """send_message("next") with the notice pending, through the real
    api_call; `answers(method)` raises or returns per call. Returns the
    calls (text, timeout), the sleeps and what was held, then whether
    the notice is still pending, the later calls and what "next" logged."""
    import urllib.error
    import urllib.request
    import urllib.parse
    import notify_retry
    bot, eng, w, tg, pl, reg, cfg = build([("local", "web")])
    del bot.api_call
    bot._migration_notice_pending = True
    bot._migrated_chat_id = "-1009"
    calls, slept, held = [], [], []

    def urlopen(req, timeout=None):
        data = (dict(urllib.parse.parse_qsl(req.data.decode()))
                if req.data else {})
        calls.append((data.get("text", ""), timeout))
        return answers(len(calls))

    saved = (urllib.request.urlopen, time.sleep, notify_retry.remember)
    urllib.request.urlopen = urlopen
    time.sleep = slept.append
    notify_retry.remember = lambda ch, text, fn, *a, **k: held.append(text)
    log = io.StringIO()
    try:
        with contextlib.redirect_stdout(log):
            bot.send_message("next")
        pending = bot._migration_notice_pending
        n, k, h = len(calls), len(slept), len(held)
        quiet(bot.send_message, "later")
    finally:
        (urllib.request.urlopen, time.sleep,
         notify_retry.remember) = saved
    return (calls[:n], slept[:k], held[:h], pending, calls[n:],
            log.getvalue())


def _down(_n):
    import urllib.error
    raise urllib.error.URLError("unreachable")


def _down_then_up(n, _id=[300]):
    if n <= 4:
        _down(n)
    _id[0] += 1
    return _Resp(json.dumps({"ok": True,
                             "result": {"message_id": _id[0]}}).encode())


_c, _sl, _h, _pend, _later, _log = _notice_while_down(_down)
_notice = [c for c in _c if "-1009" in c[0]]
checks["Telegram down with the supergroup notice pending: the notice is "
       "one attempt of at most 15 s"] = (
    len(_notice) == 1 and _notice[0][1] == 15)
checks["…the message behind it keeps its own retries, and only it is "
       "held"] = (
    [c[0] for c in _c if "-1009" not in c[0]] == ["next"] * 3
    and _sl == [2, 4] and _h == ["next"])
checks["…and the notice is still pending for the next message"] = _pend
# The log says that of the notice, not the status line's "the batch's
# result follows on its own" (measured on 2cc245d: that line, for a
# notice that is no status and has no batch behind it).
checks["…and the log says the notice comes with the next message, not "
       "the status message's line"] = (
    "Telegram: not sent, and not sent again" not in _log
    and "Telegram: the supergroup notice did not go out (no answer or a "
        "temporary status) — it goes out with the next message" in _log)
_c, _sl, _h, _pend, _later, _log = _notice_while_down(_down_then_up)
checks["…which takes it once Telegram is back, before itself"] = (
    [("-1009" in t, t == "later") for t, _to in _later]
    == [(True, False), (False, True)])


# A notice Telegram refuses, also without Markdown, is dropped once, as
# it was on dc152ce: only no answer or a temporary status other than 504
# keeps it pending. Measured on
# 2cc245d with this driver: it stayed pending and cost two refused calls
# in front of every later message.
def _notice_refused(n, _id=[400]):
    if n <= 2:
        return _Resp(json.dumps({"ok": False, "error_code": 400,
                                 "description": "Bad Request: no"}).encode())
    _id[0] += 1
    return _Resp(json.dumps({"ok": True,
                             "result": {"message_id": _id[0]}}).encode())


_c, _sl, _h, _pend, _later, _log = _notice_while_down(_notice_refused)
checks["a supergroup notice Telegram refuses twice is not pending "
       "afterwards; the message behind it goes out once"] = (
    [("-1009" in t, to) for t, to in _c]
    == [(True, 15), (True, 15), (False, 60)]
    and _c[-1][0] == "next" and _sl == [] and _h == [] and not _pend)
checks["…the next message goes out without it"] = (
    [t for t, _to in _later] == ["later"])
checks["…and the log says it is refused and not sent again, with the "
       "new CHAT_ID"] = (
    "Telegram send failed: Bad Request: no" in _log
    and "Telegram: not sent, and not sent again" not in _log
    and "Telegram: the supergroup notice was refused, so it is not sent "
        "again — set CHAT_ID=-1009" in _log)


# A notice answered 504 may already be in the chat: the gateway gave up,
# Telegram may have finished. The rule of `_redeliver` and api_call holds
# for it too — the first attempt that may have been taken is the last.
# Measured on 5430dfc with this driver (504 with a JSON body for every
# notice call, ok otherwise): it stayed pending, three messages went out
# as [notice, a, notice, b, notice, c], each notice logged as "did not go
# out".
def _notice_504(n, _id=[500]):
    import urllib.error
    if n == 1:
        raise urllib.error.HTTPError(
            "https://api.telegram.org/x", 504, "Gateway Timeout", {},
            io.BytesIO(json.dumps({"ok": False, "error_code": 504,
                                   "description": "Gateway Timeout"})
                       .encode()))
    _id[0] += 1
    return _Resp(json.dumps({"ok": True,
                             "result": {"message_id": _id[0]}}).encode())


_c, _sl, _h, _pend, _later, _log = _notice_while_down(_notice_504)
checks["a supergroup notice answered 504 is one attempt and not pending "
       "afterwards; the message behind it goes out once"] = (
    [("-1009" in t, to) for t, to in _c] == [(True, 15), (False, 60)]
    and _c[-1][0] == "next" and _sl == [] and _h == [] and not _pend)
checks["…the next message goes out without the 504 notice"] = (
    [t for t, _to in _later] == ["later"])
checks["…and the log says it may have arrived and is not sent again, "
       "not that it did not go out"] = (
    "did not go out" not in _log
    and "Telegram: not sent, and not sent again" not in _log
    and "Telegram: the supergroup notice was answered 504, so it may "
        "have arrived — it is not sent again; if it is not in the chat, "
        "set CHAT_ID=-1009" in _log)


# Only the 504 is "maybe taken". A 503 is "not now" — nothing landed, so
# the notice stays pending and comes with the next message.
def _notice_503(n, _id=[600]):
    import urllib.error
    if n == 1:
        raise urllib.error.HTTPError(
            "https://api.telegram.org/x", 503, "Service Unavailable", {},
            io.BytesIO(json.dumps({"ok": False, "error_code": 503,
                                   "description": "Service Unavailable"})
                       .encode()))
    _id[0] += 1
    return _Resp(json.dumps({"ok": True,
                             "result": {"message_id": _id[0]}}).encode())


_c, _sl, _h, _pend, _later, _log = _notice_while_down(_notice_503)
checks["a supergroup notice answered 503 stays pending and comes with "
       "the next message, before it"] = (
    [("-1009" in t, to) for t, to in _c] == [(True, 15), (False, 60)]
    and _pend and [("-1009" in t, t == "later") for t, _to in _later]
    == [(True, False), (False, True)]
    and "Telegram: the supergroup notice did not go out" in _log
    and "answered 504" not in _log)

# ═════ 4. a message that cannot be edited ══════════════════════════════
bot, eng, w, tg, pl, reg, cfg = build(NINE, ids=False)
ok, err = run_all(bot, reg)
loud = tg.loud()
checks["an opening Telegram answered without a message id is never "
       "edited; the closing message is the whole result"] = (
    ok and tg.edit_calls() == [] and len(loud) == 2
    and loud[1] == "*Update Result:*\n\n" + "\n".join(
        grouped(NINE, lambda n: f"✅ `{n}`: updated")))

# The same with a failure: no status to show it in, so the failure is
# not said on its own either; the closing result lists it, as the
# batch said it before UX1 (a start and a result).
bot, eng, w, tg, pl, reg, cfg = build(NINE, ids=False)
w.fail["cache"] = "pull failed"
ok, err = run_all(bot, reg)
loud = tg.loud()
checks["…a failure under such an opening is not said on its own; the "
       "closing result lists it"] = (
    ok and len(loud) == 2 and "❌ `cache`: pull failed" in loud[1]
    and loud[1].startswith("*Update Result:*\n\n"))

# ═════ 5. a result too long for one message ════════════════════════════
bot, eng, w, tg, pl, reg, cfg = build(NINE)
for _h, n in NINE:
    w.msg[n] = "rolled back: " + ("x" * 600)
ok, err = run_all(bot, reg)
_edits = tg.edit_calls()
loud = tg.loud()
# As the status shows them: under their host, without @host (UX6).
_lines = [f"✅ `{n}`: " + w.msg[n] for h, n in NINE]
checks["every text a long batch sends or edits stays within Telegram's "
       "4096 characters"] = ok and all(
    len(d.get("text", "")) <= 4096 for d, _kw in tg.sends() + _edits)
checks["…its last edit is the end of the result, not a running line"] = (
    bool(_edits) and _edits[-1][0].get("text", "").startswith(
        "*Update Result:*")
    and _lines[-1] in _edits[-1][0].get("text", ""))
checks["…and the whole result goes out in the closing messages"] = (
    all(any(x in t for t in loud[1:]) for x in _lines))

# ═════ 6. BOT_LABEL ════════════════════════════════════════════════════
bot, eng, w, tg, pl, reg, cfg = build(NINE[:2], label="🖥 pve1")
ok, err = run_all(bot, reg)
_edits = tg.edit_calls()
checks["with a BOT_LABEL every edit keeps the label in front, as the "
       "opening has it"] = (
    ok and bool(_edits) and tg.loud()[0].startswith("🖥 pve1 · ")
    and all(d.get("text", "").startswith("🖥 pve1 · ") for d, _kw in _edits))

# A status near the limit, sent again after a refused edit with a label
# in front: one message, and the next edit goes to it. Measured on
# 8eaa3c1: the label counted against the limit, so 3897 characters went
# out as 3898 + 7, the status took the id of the 7, and every later edit
# put the whole status there and left a stale first part behind.
import live_status as _ls                                   # noqa: E402
bot, eng, w, tg, pl, reg, cfg = build(
    NINE[:1], label="🖥 pve1", edit_answer=lambda n: "gone" if n == 1
    else "ok")
_big = _ls.render("⏳ Updating · 100/121", ["✅ `c`: " + "y" * 34] * 120,
                 "`x`", ["a"])
_st = _ls.LiveStatus(bot, {"ok": True, "result": {"message_id": 5}}, "")
_ok1, _r1 = attempt(quiet, _st.show, _big)
_again = tg.silent()
_ok2, _r2 = attempt(quiet, _st.show, _big[:-1] + "b")
_last = tg.edit_calls()[-1][0] if tg.edit_calls() else {}
checks["with a BOT_LABEL a status near the limit sent again is one "
       "message, label in front"] = (
    _ok1 and _r1 is True and len(_big) == 3900 and len(_again) == 1
    and _again[0].get("text") == "🖥 pve1 · " + _big)
checks["…and the next edit goes to that message"] = (
    _ok2 and _r2 is True and len(_again) == 1 and _last.get("message_id")
    == tg.next_id and len(_last.get("text", "")) <= 4096)

# A label longer than the room a split leaves it (188 with the label's
# " · "). Measured on 5fbae27: with 190 characters the status sent again
# went out as 4083 + 9 characters and lived on in the 9; with 300 as
# 4067 + 135, and every edit was 4203 characters, over Telegram's 4096. A status
# sent again is never split now, and a status, sent again or edited, is
# cut to what one message holds.
for _lab in ("L" * 190, "L" * 300):
    bot, eng, w, tg, pl, reg, cfg = build(
        NINE[:1], label=_lab, edit_answer=lambda n: "gone" if n == 1
        else "ok")
    _st = _ls.LiveStatus(bot, {"ok": True, "result": {"message_id": 5}}, "")
    _ok1, _r1 = attempt(quiet, _st.show, _big)
    _again = tg.silent()
    _ok2, _r2 = attempt(quiet, _st.show, _big[:-1] + "b")
    _ed = [d for d, _kw in tg.edit_calls()]
    checks[f"with a BOT_LABEL of {len(_lab)} characters a status near the "
           f"limit sent again is one message within 4096, label in front"] = (
        _ok1 and _r1 is True and len(_again) == 1
        and len(_again[0].get("text", "")) <= 4096
        and _again[0].get("text", "").startswith(_lab + " · "))
    checks[f"…({len(_lab)}) every edit stays within 4096, the next one "
           f"goes to that message"] = (
        _ok2 and _r2 is True and len(_ed) == 2
        and all(len(d.get("text", "")) <= 4096 for d in _ed)
        and _ed[-1].get("message_id") == tg.next_id)

# A message that fits on its own is not split for the label in front:
# a batch's opening is a normal send, and its id is the status's. Since
# the status sent again is `single`, this is the only check on the room
# a normal send gives the label.
bot, eng, w, tg, pl, reg, cfg = build(NINE[:1], label="🖥 pve1")
_ok1, _r1 = attempt(quiet, bot.send_message, _big)
_parts = [d.get("text", "") for d, _kw in tg.sends()]
checks["a message near the limit with a BOT_LABEL in front is one "
       "message, not split for the label (a batch's opening)"] = (
    _ok1 and _parts == ["🖥 pve1 · " + _big]
    and _ls.message_id_of(_r1) == tg.next_id)

# A long message with a label is still split, every part within 4096.
bot, eng, w, tg, pl, reg, cfg = build(NINE[:1], label="🖥 pve1")
quiet(bot.send_message, "\n".join("z" * 70 for _ in range(120)))
_parts = [d.get("text", "") for d, _kw in tg.sends()]
checks["…a message too long for one is still split with a label, each "
       "part within Telegram's 4096"] = (
    len(_parts) == 3 and all(len(t) <= 4096 for t in _parts)
    and _parts[0].startswith("🖥 pve1 · "))
# A label far longer than anyone sets: the room it gets is capped, so a
# part still fits.
bot, eng, w, tg, pl, reg, cfg = build(NINE[:1], label="L" * 300)
quiet(bot.send_message, "\n".join("z" * 70 for _ in range(120)))
_parts = [d.get("text", "") for d, _kw in tg.sends()]
checks["…and with a label of 300 characters"] = (
    len(_parts) >= 3 and all(len(t) <= 4096 for t in _parts))

# ═════ 7. the batch's own guard ════════════════════════════════════════
bot, eng, w, tg, pl, reg, cfg = build(NINE[:3])


def _boom(*a, **k):
    raise RuntimeError("progress exploded")


_ups = [{"name": n, "image": f"{n}:2", "host": h} for h, n in NINE[:3]]
ok, out = attempt(quiet, eng._process_update_batch, _ups,
                  reg.local.checker, auto=False, progress=_boom)
checks["a progress hook that raises does not stop the batch: every "
       "container is updated"] = (
    ok and len(w.order) == 3 and out[1] == 3)

# A status that cannot even be rendered (a display name that raises):
# the opening is left out, the update runs, the result is still sent.
bot, eng, w, tg, pl, reg, cfg = build(NINE)


def _bad_name(u):
    raise RuntimeError("no name")


bot._display_name = _bad_name
ok, err = run_all(bot, reg)
checks["a status that cannot be rendered takes no update down: all nine "
       "ran and the result is sent"] = (
    ok and len(w.order) == 9 and bool(tg.loud())
    and tg.loud()[-1].startswith("*Update Result:*"))

# A cooldown after a container: its outcome is in the status message
# before the wait, which can be minutes, not after it.
from update_engine import host_store as _hs                 # noqa: E402
bot, eng, w, tg, pl, reg, cfg = build(NINE[:3])
_hs(eng, "local").set_cooldown("web", 60)
_waits = []
eng._sleep = lambda sec: _waits.append((sec, tg.showing()))
ok, err = run_all(bot, reg)
checks["during a container's cooldown the status already shows its "
       "result"] = (
    ok and len(_waits) == 1 and _waits[0][0] == 60
    and "✅ `web`: updated" in _waits[0][1])

# ═════ 8. the queue drain ══════════════════════════════════════════════
_DRAIN = [("local", "web"), ("local", "db"), ("local", "cache")]
bot, eng, w, tg, pl, reg, cfg = build(_DRAIN)
held = quiet(eng.claim_update)
ok_q, _out = attempt(quiet, eng.claim_or_queue_many,
                     ["web", "db", "cache"])
quiet(eng.release_update)
drained = join_drainers(eng)
time.sleep(0.05)
loud = tg.loud()
_res = [f"✅ {label_of(h, n)}: updated" for h, n in _DRAIN]
checks["three queued updates drained notify twice: the opening and the "
       "closing line"] = (
    held and ok_q and drained and len(w.order) == 3 and len(loud) == 2)
checks["…no 'Updating …' message of its own per entry"] = not any(
    t.startswith("⏳ Updating `") for t in loud)
checks["…the opening shows the first running and the others waiting"] = (
    bool(loud) and loud[0].startswith("⏳ Updating · 0/3")
    and "⏳ `web`" in loud[0] and "· `db`" in loud[0]
    and "· `cache`" in loud[0])
checks["…each entry is shown running when its update starts"] = all(
    f"⏳ {label_of(h, n)}" in w.seen.get((h, n), "") for h, n in _DRAIN)
_edits = tg.edit_calls()
checks["…the last edit holds the three results and 'all done'"] = (
    bool(_edits) and _edits[-1][0].get("text") ==
    "*Update Result* · `local`:\n\n" + "\n".join(_res)
    + "\n✅ All updates completed.")
checks["…the closing line counts them and says all is done"] = (
    len(loud) == 2 and loud[1] ==
    "*Update Result* · `local`: 3 updated\n✅ All updates completed.")
checks["…the other channels get a card per entry and no line of the "
       "status"] = sorted(pl.cards) == sorted(
    (n, True) for _h, n in _DRAIN) and pl.texts == []

bot, eng, w, tg, pl, reg, cfg = build(_DRAIN)
w.fail["db"] = "pull failed"
quiet(eng.claim_update)
attempt(quiet, eng.claim_or_queue_many, ["web", "db", "cache"])
quiet(eng.release_update)
join_drainers(eng)
time.sleep(0.05)
loud = tg.loud()
checks["a drained entry that fails notifies at once, before the next "
       "entry starts"] = (
    "❌ `db`: pull failed" in loud
    and "❌ `db`: pull failed" in w.loud_at.get(("local", "cache"), []))

# Pinned between the drain's own question and the batch's (the batch
# asks again right before the update, Q16g): shown running, then held.
# The status says so instead of staying at "running", and no empty
# closing line follows the sentence that told it.
bot, eng, w, tg, pl, reg, cfg = build(_DRAIN[:1])
_asked = []
_real_held = eng.held_back


def _late_pin(key, **kw):
    # Only the batch hands its checker over with labels; the queue's and
    # the drain's own questions name no checker, and `run_keys`' before
    # "running" (UX8) asks without labels. A pin set during the wait is
    # seen by the batch's alone.
    _asked.append(key)
    return ("pinned" if kw.get("checker") is not None and kw.get("labels")
            else None)


eng.held_back = _late_pin
quiet(eng.claim_update)
attempt(quiet, eng.claim_or_queue_many, ["web"])
quiet(eng.release_update)
join_drainers(eng)
time.sleep(0.05)
loud = tg.loud()
_pinned = bot.t("update_queue_skipped_pinned", name="web")
checks["an entry held at the batch's own check after it was shown running: "
       "the status ends with why, not at 'running'"] = (
    len(w.order) == 0 and _pinned in tg.showing()
    and "⏳ `web`" not in tg.showing())
checks["…and the sentence is the only message after the opening"] = (
    len(loud) == 2 and loud[0].startswith("⏳ Updating · 0/1")
    and loud[1] == _pinned)

# A drain whose status edits raise: every entry still runs, and each is
# reported once, as the success it was.
bot, eng, w, tg, pl, reg, cfg = build(_DRAIN, edit_answer=lambda n: "raise")
sys.stdout = io.StringIO()          # the drainer's log lines, not ours
quiet(eng.claim_update)
attempt(quiet, eng.claim_or_queue_many, ["web", "db", "cache"])
quiet(eng.release_update)
join_drainers(eng)
time.sleep(0.05)
sys.stdout = _OUT
checks["a drain whose status edits raise still runs every entry, each "
       "reported once as a success"] = (
    len(w.order) == 3 and sorted(pl.cards) == sorted(
        (n, True) for _h, n in _DRAIN)
    and not any(t.startswith("❌") for t in tg.loud()))

# A drain whose closing line cannot be sent: the drainer still gives its
# slot back, so the next queued entry runs.
bot, eng, w, tg, pl, reg, cfg = build(_DRAIN[:2])
_real_line = eng.broadcast.update_line


def _closing_raises(text):
    # "*Update Result:*", or "*Update Result* · `local`:" since UX6.
    if text.startswith("*Update Result"):
        raise RuntimeError("closing line broke")
    return _real_line(text)


eng.broadcast.update_line = _closing_raises
sys.stdout = io.StringIO()          # the drainers' log lines, not ours
quiet(eng.claim_update)
attempt(quiet, eng.claim_or_queue_many, ["web"])
quiet(eng.release_update)
first = join_drainers(eng)
time.sleep(0.05)
quiet(eng.claim_update)
attempt(quiet, eng.claim_or_queue_many, ["db"])
quiet(eng.release_update)
second = join_drainers(eng)
time.sleep(0.05)
sys.stdout = _OUT
checks["a drain whose closing line raises still frees its slot: the next "
       "queued entry runs"] = (
    first and second and w.order == [("local", "web"), ("local", "db")])

# One entry drained outside a drainer (as the tests call it): its own
# status message, opened and closed.
bot, eng, w, tg, pl, reg, cfg = build([("local", "web")])
quiet(eng.claim_update)
ok, _r = attempt(quiet, eng._drain_one, "web")
quiet(eng.release_update, kick=False)
loud = tg.loud()
checks["an entry drained on its own gets a status message of its own, "
       "opened and closed"] = (
    ok and len(loud) == 2 and loud[0].startswith("⏳ Updating · 0/1")
    and loud[1] == ("*Update Result* · `local`: 1 updated\n✅ All updates "
                    "completed."))

# ═════ 9. the scheduled batch ══════════════════════════════════════════
_AUTO = [("local", "web"), ("local", "db"), ("local", "cache")]
bot, eng, w, tg, pl, reg, cfg = build(_AUTO)
cfg.auto_update_all = True
_ups = [{"name": n, "image": f"{n}:2", "host": h} for h, n in _AUTO]
ok, err = attempt(quiet, bot.handle_autoupdates, _ups, reg.local.checker)
loud = tg.loud()
# Each name quoted once. Until UX4 they came out doubled (``web``):
# `_display_name` already quotes a name and the list quoted it again.
_opening = ("⚡ Auto-updating 3 container(s): `web`, `db`, `cache`")
checks["the scheduled batch notifies twice in Telegram: its announcement "
       "and the closing line"] = (
    ok and len(loud) == 2 and loud[0] == _opening
    and loud[1] == "⚡ Auto-update complete · `local`: 3 updated")
_edits = tg.edit_calls()
checks["…in between it edits the announcement as each container runs"] = (
    len(_edits) >= 3 and all(d.get("message_id") == 101
                             for d, _kw in _edits)
    and all(f"⏳ {label_of(h, n)}" in w.seen.get((h, n), "")
            for h, n in _AUTO)
    and all("⚡ Auto-updating · " in w.seen.get((h, n), "")
            for h, n in _AUTO))
checks["…its last edit holds the whole result"] = (
    bool(_edits) and _edits[-1][0].get("text") ==
    "⚡ Auto-update complete · `local`: 3 updated\n\n" + "\n".join(
        f"✅ {label_of(h, n)}: updated" for h, n in _AUTO))
checks["…the other channels get the announcement, a card each and the "
       "closing line, without the list"] = (
    pl.texts == [_opening, "⚡ Auto-update complete: 3 updated"]
    and len(pl.cards) == 3)

# A name with a source link is a link, not a link inside code — that
# showed in Telegram as a raw `[web](…)` (UX4).
bot, eng, w, tg, pl, reg, cfg = build(_AUTO[:2])
cfg.auto_update_all = True
_ups = [{"name": n, "image": f"{n}:2", "host": h} for h, n in _AUTO[:2]]
_ups[0]["source_url"] = "https://example.org/web"
ok, err = attempt(quiet, bot.handle_autoupdates, _ups, reg.local.checker)
loud = tg.loud()
checks["…a name with a source link is announced as the link, unquoted"] = (
    ok and bool(loud) and loud[0] == "⚡ Auto-updating 2 container(s): "
    "[web](https://example.org/web), `db`")

_now = datetime.now()
bot, eng, w, tg, pl, reg, cfg = build(_AUTO)
cfg.auto_update_all = True
cfg.quiet_hours_start = (_now - timedelta(hours=2)).strftime("%H:%M")
cfg.quiet_hours_end = (_now + timedelta(hours=2)).strftime("%H:%M")
_ups = [{"name": n, "image": f"{n}:2", "host": h} for h, n in _AUTO]
ok, err = attempt(quiet, bot.handle_autoupdates, _ups, reg.local.checker)
checks["in quiet hours the scheduled batch says nothing in Telegram, "
       "not even an edit, and still updates"] = (
    ok and tg.calls == [] and len(w.order) == 3)

# ═════ 10. the pieces ══════════════════════════════════════════════════
_have, ls = attempt(__import__, "live_status")
if not _have:
    ls = types.SimpleNamespace(LIMIT=3900, render=lambda *a, **k: "",
                               message_id_of=lambda r: "missing")

_long = ls.render("H", [f"✅ `c{i}`: " + "y" * 300 for i in range(40)],
                  "`now`", [f"`w{i}`" for i in range(40)])
checks["render keeps a long status under the limit with the running "
       "line, the newest result and a count of what it left out"] = (
    len(_long) <= ls.LIMIT and "⏳ `now`" in _long
    and "✅ `c39`" in _long and "· … +37" in _long and "\n… " in _long)
checks["message_id_of reads an id only from an answer that has one"] = (
    ls.message_id_of({"ok": True, "result": {"message_id": 7}}) == 7
    and ls.message_id_of(True) is None
    and ls.message_id_of({"ok": False, "result": {"message_id": 7}}) is None
    and ls.message_id_of({"ok": True, "result": {"message_id": True}})
    is None)

# ═════ 11. the supergroup notice ═══════════════════════════════════════
# Once a group was upgraded, the next message tells the chat the new
# CHAT_ID, once. It used to ride on top of that message, and since UX1
# that is often a batch's opening status, which the first edit replaces
# within a second: measured on 5fbae27, the notice was edited away on
# every opening path below. Now it is a message of its own that no edit
# touches, whichever way the batch opened.
def notice_messages(tg):
    """The sent messages that carry the notice: (message id, edited)."""
    with tg.lock:
        calls = list(tg.calls)
    ids, nid = [], 100
    for m, d, _kw in calls:
        if m == "sendMessage":
            nid += 1
            if "-1009" in d.get("text", ""):
                ids.append(nid)
    edited = {d.get("message_id") for d, _kw in tg.edit_calls()}
    return [(i, i in edited) for i in ids]


def with_notice(pending):
    built = build(pending)
    built[0]._migration_notice_pending = True
    built[0]._migrated_chat_id = "-1009"
    return built


def _ran_update_all(bot, eng, reg, ups):
    return attempt(quiet, bot.run_updates, reg.local.checker)


def _ran_update_list(bot, eng, reg, ups):
    return attempt(quiet, bot.run_updates, reg.local.checker, updates=ups)


def _ran_drain(bot, eng, reg, ups):
    quiet(eng.claim_update)
    attempt(quiet, eng.claim_or_queue_many, [u["name"] for u in ups])
    quiet(eng.release_update)
    done = join_drainers(eng)
    time.sleep(0.05)
    return done, None


def _ran_auto(bot, eng, reg, ups):
    bot.config.auto_update_all = True
    return attempt(quiet, bot.handle_autoupdates, ups, reg.local.checker)


_THREE = [("local", "web"), ("local", "db"), ("local", "cache")]
for _path, _run, _head in (
        ("'Update all'", _ran_update_all, "⏳ Updating · 0/3"),
        ("a batch handed its list (/update <pattern>)", _ran_update_list,
         "⏳ Updating · 0/3"),
        ("the queue drain", _ran_drain, "⏳ Updating · 0/3"),
        ("the scheduled batch", _ran_auto, "⚡ Auto-updating 3")):
    bot, eng, w, tg, pl, reg, cfg = with_notice(_THREE)
    _ups = [{"name": n, "image": f"{n}:2", "host": h} for h, n in _THREE]
    ok, _r = _run(bot, eng, reg, _ups)
    _notes = notice_messages(tg)
    _texts = [d.get("text", "") for d, _kw in tg.sends()]
    _status = next((i for i, t in enumerate(_texts, start=101)
                    if t.startswith(_head)), None)
    checks[f"{_path}: the supergroup notice is a message of its own that "
           f"no status edit replaces"] = (
        ok and len(_notes) == 1 and _notes[0][1] is False)
    checks[f"…({_path}) the batch's status still opens on its own and is "
           f"the message edited"] = (
        ok and _status is not None and len(w.order) == 3
        and bool(tg.edit_calls())
        and all(d.get("message_id") == _status
                for d, _kw in tg.edit_calls()))

checks["no thread died on the way"] = THREAD_ERRORS == []

# ── verdict ────────────────────────────────────────────────────────────
sys.stdout = _OUT
print("UX1 — a batch of updates is one Telegram message that runs along")
failed = 0
for name, ok in checks.items():
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    failed += not ok
print(f"{len(checks) - failed}/{len(checks)} passed")
sys.exit(1 if failed else 0)
