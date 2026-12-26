#!/usr/bin/env python3
"""A queued answer names what runs, and a result names its host (UX6).

My live test on 22.11.2026: "Update all" on local ran six containers, I
tapped a seventh, and the answer said "`web` is being updated right now"
and "position 1". The five other containers of the running batch were
nowhere, and "position 1" read as "next". Now the answer says what is
running, how far it is and how much of it is left ("Running now ·
`local`: `web`, 1/6, then 5 more"), and the place is said to come after
that — in Telegram, Discord and the Web UI's banner.

The same source feeds the status messages. A queued entry that waits
behind a batch on one host is added to that batch's status message when
the drain works it off, instead of opening a message of its own; a
scheduled pass over several hosts and `/update <pattern> @all` are one
status message over all their hosts, the lines grouped by host. And a
result names its host in the heading ("*Update Result* · `nas`: 3
updated") with no `@nas` on its lines (Andreas, 28.11.2026: "Teilweise
wird der Host nicht überall erwähnt?") — local too, once more than one
host is managed. A single-host install reads as before.

Driven on a real `TelegramBot` with its real `send_message` and
`edit_message_text`, a real `UpdateEngine`, the real batch, `run_keys`,
queue, drainer, broadcast seam, `handle_autoupdates`, the scheduler's
real `_run`, a real `DiscordBot` and the Web UI's real status page.
Stand-ins replace the environment only: Telegram's HTTP API, a checker
per host whose `update_container` records and can run a tap in the
middle of an update, the notifier plugins. The fixture is the one of
scripts/test_live_status.py, copied: that procedure runs its checks
when it is imported.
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
THREAD_ERRORS = []
#: What a tap or request run in the middle of an update raised.
HOOK_ERRORS = []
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


# ── the world (as in test_live_status) ─────────────────────────────────
class Telegram:
    """Telegram's HTTP API as `api_call` sees it: every send gets an id,
    every edit lands."""

    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()
        self.next_id = 100

    def __call__(self, method, data=None, **kw):
        data = dict(data or {})
        with self.lock:
            self.calls.append((method, data, kw))
            if method == "sendMessage":
                self.next_id += 1
                return {"ok": True, "result": {"message_id": self.next_id}}
            return {"ok": True, "result": {}}

    def sends(self):
        """(message id, text, notifies) of every message sent."""
        out, nid = [], 100
        with self.lock:
            calls = list(self.calls)
        for m, d, _kw in calls:
            if m == "sendMessage":
                nid += 1
                out.append((nid, d.get("text", ""),
                            d.get("disable_notification") != "true"))
        return out

    def loud(self):
        return [t for _i, t, loud in self.sends() if loud]

    def edits(self):
        with self.lock:
            return [(d.get("message_id"), d.get("text", ""))
                    for m, d, _kw in self.calls if m == "editMessageText"]

    def text_of(self, mid):
        """What message `mid` shows now."""
        last = None
        for i, t, _l in self.sends():
            if i == mid:
                last = t
        for i, t in self.edits():
            if i == mid:
                last = t
        return last


class Plugins:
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
    def __init__(self, host, world):
        self.host = host
        self.world = world
        self.backend = types.SimpleNamespace(name=host)

    def netns_target_name(self, name):
        return None

    def _get_pinned(self):
        return list(self.world.pinned)

    def get_container_labels(self, name):
        return {}

    @staticmethod
    def label_bool(labels, key):
        return None

    def update_container(self, name, image, **kw):
        self.world.order.append((self.host, name))
        hook = self.world.during.pop((self.host, name), None)
        if hook is not None:
            # Somebody taps or asks while this one is being updated.
            try:
                hook()
            except Exception as e:                          # noqa: BLE001
                self.world.hook_errors.append(f"{type(e).__name__}: {e}")
        fail = self.world.fail.get(name)
        if fail:
            return False, fail
        return True, "updated"

    def check_all(self):
        hook = getattr(self.world, "at_check", {}).get(self.host)
        if hook is not None:
            hook()
        return [dict(u) for u in self.world.found.get(self.host, [])]

    def cleanup_images(self):
        return True, "pruned"

    def get_disk_usage(self):
        return (10, 90, 100)

    def check_disk_usage(self):
        return "ok", 10, 100.0

    def reclaimable_bytes(self):
        return 0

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
    def __init__(self, hosts, multi=True):
        self._hosts = hosts
        self.is_multi = multi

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

    def checkers(self):
        return [(h.checker, h.name) for h in self._hosts]


class World:
    def __init__(self):
        self.order = []
        self.fail = {}
        self.during = {}
        self.hook_errors = HOOK_ERRORS
        self.found = {}
        self.pinned = []


def build(pending, *, hosts=None, multi=True):
    from config import Config
    from container_store import ContainerStore
    from update_engine import UpdateEngine
    from telegram_bot import TelegramBot
    from broadcast import Broadcast
    tmp = tempfile.mkdtemp(prefix="ux6-")
    saved = dict(os.environ)
    os.environ.update({"DATA_DIR": tmp, "BOT_TOKEN": "123:abc",
                       "CHAT_ID": "4242", "LANGUAGE": "en"})
    try:
        config = Config.from_env()
    finally:
        os.environ.clear()
        os.environ.update(saved)
    config.language = "en"
    config.bot_label = ""
    config.disk_warn_auto_cleanup = False
    store = ContainerStore(config)
    world = World()
    names = hosts or sorted({h for h, _n in pending} | {"local"},
                            key=lambda h: (h != "local", h))
    reg = Registry([Host(h, Checker(h, world)) for h in names], multi=multi)
    eng = UpdateEngine(config, store, hosts=reg, sleep=lambda s: None)
    eng._clock = lambda: 1000.0
    eng._enrich_with_source_url = lambda us: None
    bot = TelegramBot(config, store, eng, hosts=reg)
    bot._enrich_with_source_url = lambda us: None
    tg = Telegram()
    bot.api_call = tg
    plugins = Plugins()
    bot.notifier = plugins
    seam = Broadcast(telegram=bot, notifier=plugins, log=lambda *a: None)
    bot.broadcast = seam
    eng.broadcast = seam
    with open(config.pending_file, "w", encoding="utf-8") as fh:
        json.dump([{"name": n, "image": f"{n}:2", "host": h}
                   for h, n in pending], fh)
    return types.SimpleNamespace(bot=bot, eng=eng, w=world, tg=tg,
                                 pl=plugins, reg=reg, cfg=config)


def quiet(fn, *a, **kw):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a, **kw)


def settle(eng, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if getattr(eng, "_drainer", None) is None and not eng._update_queue:
            time.sleep(0.05)
            if getattr(eng, "_drainer", None) is None:
                return True
        time.sleep(0.02)
    return False


def entries(pairs):
    return [{"name": n, "image": f"{n}:2", "host": h} for h, n in pairs]


def answers(tg, word="queued"):
    """The texts sent that answer a request with the queue."""
    return [t for _i, t, _l in tg.sends() if word in t]


SIX = [("local", n) for n in ("web", "db", "cache", "proxy", "media",
                              "auth")]


def run_six(world, during, extra=("extra",)):
    """"Update all" over SIX on local (handed its list), with `during`
    {(host, name): fn} run in the middle of those updates."""
    pend = SIX + [("local", n) for n in extra]
    x = build(pend + [("nas", "photos")])
    for k, fn in during.items():
        x.w.during[k] = (lambda fn=fn: quiet(fn, x))
    ok, err = attempt(quiet, x.bot.run_updates, x.reg.local.checker,
                      updates=entries(SIX))
    x.ok = ok and settle(x.eng)
    x.err = err
    return x


# ═════ 1. a tap while "Update all" runs on local ══════════════════════
x = run_six(None, {("local", "web"): lambda x: x.bot._run_single_update(
    x.reg.local.checker, "extra")})
ans = answers(x.tg)
checks["a tap queued behind 'Update all' names what runs, how far and "
       "what is left: 1/6, then 5 more"] = (
    x.ok and len(ans) == 1
    and ans[0].startswith("⏳ Running now · `local`: `web`, 1/6, then 5 "
                          "more.\n"))
checks["…and says its place comes after that"] = (
    len(ans) == 1 and ans[0].endswith(
        "\n🕒 `extra` queued after that — position 1. It runs when its "
        "turn comes."))
# Tapped again while it waits: the job line stays in front, and the
# answer says how long it has waited rather than its place.
def _tap_twice(x):
    x.bot._run_single_update(x.reg.local.checker, "extra")
    x.bot._run_single_update(x.reg.local.checker, "extra")


x2 = run_six(None, {("local", "web"): _tap_twice})
_again = answers(x2.tg, "in the queue for")
checks["a second tap on a queued container names the job too, then how "
       "long it has waited"] = (
    x2.ok and len(_again) == 1
    and _again[0].startswith("⏳ Running now · `local`: `web`, 1/6, then 5 "
                             "more.\n🕒 `extra` has been in the queue for "))
x3 = run_six(None, {("local", "cache"): lambda x: x.bot._run_single_update(
    x.reg.local.checker, "extra")})
ans = answers(x3.tg)
checks["…further on it says 3/6, then 3 more"] = (
    x3.ok and len(ans) == 1
    and ans[0].startswith("⏳ Running now · `local`: `cache`, 3/6, then 3 "
                          "more.\n"))
x6 = run_six(None, {("local", "auth"): lambda x: x.bot._run_single_update(
    x.reg.local.checker, "extra")})
ans = answers(x6.tg)
checks["…on the last container nothing is left after it"] = (
    x6.ok and len(ans) == 1
    and ans[0].startswith("⏳ Running now · `local`: `auth`, 6/6.\n"))

# The tapped one runs after the batch, and its line joins the batch's
# status message: opening and closing notify, nothing else does.
loud = [t for t in x.tg.loud() if "queued" not in t]
_open = x.tg.sends()[0][0] if x.tg.sends() else None
_final = x.tg.text_of(_open) or ""
checks["the queued tap is worked off after the batch, into the batch's "
       "own status message"] = (
    x.ok and x.w.order[-1] == ("local", "extra")
    and "✅ `extra`: updated" in _final
    and all(i == _open for i, _t in x.tg.edits()))
checks["…so the batch and its queue notify twice: the opening and one "
       "closing line over all seven"] = (
    len(loud) == 2 and loud[1] == "*Update Result* · `local`: 7 updated")
checks["…and the status message ends with the whole result under the "
       "host's heading"] = _final.startswith(
    "*Update Result* · `local`:\n\n✅ `web`: updated")

# A tap while the drain works that queue off: the drain's job is the one
# entry it runs, and the place counts the queue.
x = run_six(None, {
    ("local", "web"): lambda x: x.bot._run_single_update(
        x.reg.local.checker, "extra"),
    ("local", "extra"): lambda x: x.bot._run_single_update(
        x.reg.local.checker, "extra2")},
    extra=("extra", "extra2"))
ans = answers(x.tg)
checks["a tap while the drain runs a queued entry names that entry alone"] = (
    x.ok and len(ans) == 2
    and ans[1].startswith("⏳ Running now · `local`: `extra`.\n"))
loud = [t for t in x.tg.loud() if "queued" not in t]
checks["…and the drain keeps going in the same status: still two "
       "notifications, eight updated"] = (
    len(loud) == 2 and loud[1] == "*Update Result* · `local`: 8 updated")

# While the drain runs the tapped one, the status counts on from the
# batch's six.
_cap = {}
x = run_six(None, {
    ("local", "web"): lambda x: x.bot._run_single_update(
        x.reg.local.checker, "extra"),
    ("local", "extra"): lambda x: _cap.update(
        text=x.tg.text_of(x.tg.sends()[0][0]) or "")})
checks["…and counts on from the batch: 6/7 while the tapped one runs"] = (
    x.ok and _cap.get("text", "").startswith("⏳ Updating · 6/7 · `local`"))

# The drain held back (a scheduled pass between two steps): no drainer
# takes the status, so the batch closes it itself, and the drain later
# opens its own.
pend = SIX + [("local", "extra")]
x = build(pend + [("nas", "photos")])
quiet(x.eng.hold_drain)
x.w.during[("local", "web")] = lambda: quiet(
    x.bot._run_single_update, x.reg.local.checker, "extra")
ok, _e = attempt(quiet, x.bot.run_updates, x.reg.local.checker,
                 updates=entries(SIX))
_before = [t for t in x.tg.loud() if "queued" not in t]
quiet(x.eng.let_drain_go)
settle(x.eng)
_after = [t for t in x.tg.loud() if "queued" not in t]
checks["with nobody to take it, the batch closes its status itself"] = (
    ok and _before[-1:] == ["*Update Result* · `local`: 6 updated"])
checks["…and the drain that comes later says its own"] = (
    _after[-1:] == ["*Update Result* · `local`: 1 updated"]
    and x.w.order[-1] == ("local", "extra"))

# The tapped one is pinned while the batch runs: the drain runs nothing,
# and still closes the batch's status with its closing line.
x = run_six(None, {
    ("local", "web"): lambda x: x.bot._run_single_update(
        x.reg.local.checker, "extra"),
    ("local", "db"): lambda x: x.w.pinned.append("extra")})
loud = [t for t in x.tg.loud() if "queued" not in t]
checks["a handed-on status whose drain runs nothing is still closed, with "
       "the batch's count"] = (
    x.ok and ("local", "extra") not in x.w.order
    and loud[-1:] == ["*Update Result* · `local`: 6 updated"])

# Nothing queued: the batch closes before it gives the lock back, as it
# did, so what the release hands on comes after the result.
x = build(SIX[:2])
_at_release = []
_real_release = x.eng.release_update


def _release(*a, **k):
    _at_release.append(list(x.tg.loud()))
    return _real_release(*a, **k)


x.eng.release_update = _release
ok, _e = attempt(quiet, x.bot.run_updates, x.reg.local.checker)
checks["with nothing queued the closing line goes out before the release"] = (
    ok and bool(_at_release)
    and _at_release[0][-1:] == ["*Update Result* · `local`: 2 updated"])

# What ran is forgotten: at the end of a host's batch while the run goes
# on to another host, and at the release of a batch that raised.
MIX0 = [("local", "web"), ("local", "db"), ("nas", "web"), ("nas", "photos"),
        ("local", "extra")]
x = build(MIX0)
x.w.during[("nas", "web")] = lambda: quiet(
    x.bot._run_single_update, x.reg.local.checker, "extra")
ok, _e = attempt(quiet, x.bot.run_updates, x.reg.local.checker,
                 updates=entries(MIX0[:4]))
settle(x.eng)
checks["a host whose batch is done names no job while the run goes on "
       "elsewhere"] = ok and answers(x.tg) == [
    "🕒 `extra` queued — position 1. It runs when its turn comes."]

x = build(SIX)


def _cooldown_raises(*a, **k):
    raise RuntimeError("cooldown exploded")


x.eng._maybe_cooldown = _cooldown_raises
ok, _e = attempt(quiet, x.bot.run_updates, x.reg.local.checker)
quiet(x.eng.claim_update)
quiet(x.bot._run_single_update, x.reg.local.checker, "db")
quiet(x.eng.drop_queued_updates)
quiet(x.eng.release_update, kick=False)
checks["a batch that raised out leaves no job behind once released"] = (
    not ok and answers(x.tg) == [
        "🕒 `db` queued — position 1. It runs when its turn comes."])

# ═════ 2. a list asked for while it runs ══════════════════════════════
x = run_six(None, {("local", "db"): lambda x: x.bot.run_updates(
    x.reg.local.checker, updates=entries([("local", "extra"),
                                          ("local", "extra2")]))},
    extra=("extra", "extra2"))
ans = answers(x.tg, "Queued")
checks["a list queued behind a running batch: the heading names the job, "
       "then what waits after it"] = (
    x.ok and len(ans) == 1 and ans[0] == (
        "⏳ Running now · `local`: `db`, 2/6, then 4 more.\n"
        "🕒 Queued after that:\n"
        "• `extra` — position 1\n"
        "• `extra2` — position 2"))

# ═════ 3. nothing known about what runs ═══════════════════════════════
# Something holds the host without a batch on it (a cleanup, the
# scheduled self-update): the answer is the one it always was.
x = build(SIX)
quiet(x.eng.claim_update)
quiet(x.bot._run_single_update, x.reg.local.checker, "web")
quiet(x.eng.drop_queued_updates)
quiet(x.eng.release_update, kick=False)
ans = answers(x.tg)
checks["with no batch running the queued answer stays as it was"] = (
    ans == ["🕒 `web` queued — position 1. It runs when its turn comes."])

# ═════ 4. Discord ═════════════════════════════════════════════════════
def _discord(x):
    from discord_bot import DiscordBot
    d = DiscordBot.__new__(DiscordBot)
    d.config = x.cfg
    d.engine = x.eng
    d.hosts = x.reg
    return d


_disc = {}


def _discord_ask(x):
    d = _discord(x)
    labels = {"extra": "extra"}
    _ok, out = attempt(x.eng.claim_or_queue_many, ["extra"])
    _disc["lines"] = (attempt(d._queued_lines, out[1], labels)
                      if _ok else (False, out))


x = run_six(None, {("local", "proxy"): _discord_ask})
_ok, lines = _disc.get("lines", (False, None))
checks["Discord: a queued request names the job on that host first"] = (
    _ok and bool(lines)
    and lines[0] == "⏳ Running now · `local`: `proxy`, 4/6, then 2 more.")
checks["…and its place comes after that"] = (
    _ok and len(lines) > 1 and lines[1] ==
    "🕒 `extra` is queued after that — position 1. It runs when its turn "
    "comes.")

# ═════ 5. the Web UI's banner ═════════════════════════════════════════
def _web_page(x, path):
    import web_ui

    class _Store:
        def get_pinned(self): return []
        def get_autoupdate(self): return []
        def get_ask_before_major(self): return []
        def get_groups(self): return {}
        def get_notes(self): return {}
        def get_links(self): return {}
        def get_pending_major(self): return {}
        def is_protect_stop(self, name): return False
        def is_trust_running(self, name): return False
        def get_cooldown(self, name): return 0

    class _Page:
        def _own_container_name(self): return "docksentry"
        def get_disk_usage(self): return 42.0, 1, 2
        def read_advisories(self): return {}

    missing = "/nonexistent/docksentry-ux6"
    cfg = types.SimpleNamespace(
        language="en", auto_selfupdate=False, ui_mode="advanced",
        debug=False, disk_warn_percent=85, status_view="table",
        pending_file=missing, history_file=missing, maintenance_file=missing)
    bot = types.SimpleNamespace(engine=x.eng, hosts=x.reg)
    cls = web_ui.create_handler(cfg, _Page(), bot=bot, store=_Store())
    h = cls.__new__(cls)
    h.path = path
    out = {}
    h._send_html = lambda html, status=200: out.update(html=html)
    h._render_page = lambda content, active=None, wide=None: content
    h._get_containers = lambda: []
    h._get_pending = lambda host=None: []
    try:
        h._page_status()
    except Exception as e:                                  # noqa: BLE001
        return f"RAISED {type(e).__name__}: {e}"
    return out.get("html", "")


_web = {}


def _web_look(x):
    quiet(x.eng.claim_or_queue_many, ["extra"])
    _web["one"] = _web_page(x, "/?update=queued&pos=1")
    _web["many"] = _web_page(x, "/?update=queued&n=2")
    _web["again"] = _web_page(x, "/?update=already_queued&since=30")


x = run_six(None, {("local", "media"): _web_look})
checks["Web UI: the queued banner names the job running on the host the "
       "queue waits for"] = (
    "Running now · local: media, 5/6, then 1 more." in _web.get("one", "")
    and "This one is queued after that at position 1" in _web.get("one", ""))
checks["…for several containers too"] = (
    "Running now · local: media, 5/6, then 1 more." in _web.get("many", "")
    and "2 of the selected containers wait in the queue after that"
    in _web.get("many", ""))
checks["…and the already-queued banner names the job first"] = (
    "Running now · local: media, 5/6, then 1 more. This container has "
    "been waiting in the queue for" in _web.get("again", ""))
_idle = _web_page(build(SIX), "/?update=queued&pos=1")
checks["…with nothing running the banner says what it said"] = (
    "Another update is running. This one is queued at position 1" in _idle
    and "Running now" not in _idle)

# ═════ 6. the host in the result's heading ════════════════════════════
NAS3 = [("nas", n) for n in ("web", "backup", "photos")]
x = build(NAS3)
ok, _e = attempt(quiet, x.bot.run_updates, x.reg.local.checker)
sends = x.tg.sends()
_open = sends[0][0] if sends else None
_final = x.tg.text_of(_open) or ""
checks["a batch on one host of several: the progress heading names the "
       "host, the lines carry no @host"] = (
    ok and bool(sends) and sends[0][1].startswith("⏳ Updating · 0/3 · `nas`")
    and "· `web`\n" in sends[0][1] + "\n" and "@nas" not in sends[0][1])
checks["…the result heading names it, the lines do not"] = (
    _final == "*Update Result* · `nas`:\n\n✅ `web`: updated\n"
              "✅ `backup`: updated\n✅ `photos`: updated")
checks["…and the closing line names it with the count"] = (
    x.tg.loud()[-1:] == ["*Update Result* · `nas`: 3 updated"])

x = build(SIX[:2])
ok, _e = attempt(quiet, x.bot.run_updates, x.reg.local.checker)
checks["…local is named too once several hosts are managed"] = (
    ok and x.tg.loud()[-1:] == ["*Update Result* · `local`: 2 updated"])

x = build(SIX[:2], hosts=["local"], multi=False)
ok, _e = attempt(quiet, x.bot.run_updates, x.reg.local.checker)
_final = x.tg.text_of(x.tg.sends()[0][0]) if x.tg.sends() else ""
checks["…a single-host install reads as before"] = (
    ok and x.tg.loud()[-1:] == ["*Update Result:* 2 updated"]
    and _final.startswith("*Update Result:*\n\n✅ `web`: updated")
    and x.tg.sends()[0][1].startswith("⏳ Updating · 0/2\n"))

# A failure is still said at once, and there it names its host: that
# message has no heading.
x = build(NAS3)
x.w.fail["backup"] = "pull failed"
ok, _e = attempt(quiet, x.bot.run_updates, x.reg.local.checker)
checks["…a failure said at once keeps its @host (no heading there)"] = (
    ok and "❌ `backup` @nas: pull failed" in x.tg.loud()
    and "❌ `backup`: pull failed" in (x.tg.text_of(x.tg.sends()[0][0])
                                      or ""))

# Over several hosts: one heading, the lines grouped under each host.
MIX = [("local", "web"), ("local", "db"), ("nas", "web"), ("nas", "photos")]
x = build(MIX)
ok, _e = attempt(quiet, x.bot.run_updates, x.reg.local.checker)
_final = x.tg.text_of(x.tg.sends()[0][0]) if x.tg.sends() else ""
checks["a batch over two hosts groups its result lines under each host"] = (
    ok and _final == "*Update Result:*\n\n🖥 `local`\n✅ `web`: updated\n"
                     "✅ `db`: updated\n🖥 `nas`\n✅ `web`: updated\n"
                     "✅ `photos`: updated")
checks["…and closes with one count over both"] = (
    x.tg.loud()[-1:] == ["*Update Result:* 4 updated"])

# The drain on its own host.
x = build(NAS3)
quiet(x.eng.claim_update)
quiet(x.eng.claim_or_queue_many, ["nas/web", "nas/backup"])
quiet(x.eng.release_update)
settle(x.eng)
loud = x.tg.loud()
_drained = x.tg.text_of(x.tg.sends()[0][0]) if x.tg.sends() else ""
checks["a queue drain on one host names it in its headings, not on its "
       "lines"] = (
    len(loud) == 2 and loud[0].startswith("⏳ Updating · 0/2 · `nas`")
    and "@nas" not in loud[0]
    and loud[1] == "*Update Result* · `nas`: 2 updated")
# The result lines are in the status's last edit, not in the two loud
# messages above.
checks["…its result lines in the status carry no @host either"] = (
    _drained == "*Update Result* · `nas`:\n\n✅ `web`: updated\n"
                "✅ `backup`: updated")

# ═════ 7. /update <pattern> @all is one status message ════════════════
# Driven from the command's own body with the host walk stood in for:
# the lookup and the scoped check are the environment here.
import container_flags as _cf                               # noqa: E402
import telegram_bot as _tb                                  # noqa: E402

x = build(MIX)
_found = {"local": entries(MIX[:2]), "nas": entries(MIX[2:])}
x.bot._select_containers = lambda arg, backend=None, host=None: (
    [u["name"] for u in _found[host.name]], None, None)


def _walk(hosts, *, checker_for, on_host, **_k):
    for h in hosts:
        on_host(types.SimpleNamespace(host=h, checker=checker_for(h),
                                      updates=_found[h.name], error=None))


_saved_walk = _cf.check_on_hosts
_cf.check_on_hosts = _walk
try:
    _before = set(threading.enumerate())
    _ok, _e = attempt(quiet, x.bot._cmd_update, "/update *",
                      x.reg.local.checker, None, 4242,
                      aim=_tb.Aim("*", list(x.reg), False, None))
    for _t in set(threading.enumerate()) - _before:
        _t.join(10)
    settle(x.eng)
finally:
    _cf.check_on_hosts = _saved_walk
# After "Checking…" and "Updating 4 container(s) matching…", which the
# command said before as well.
loud = [t for t in x.tg.loud()
        if not t.startswith("🔍") and "matching" not in t]
checks["/update <pattern> @all over two hosts is one status message: "
       "opening and one closing line"] = (
    _ok and len(x.w.order) == 4 and len(loud) == 2
    and loud[0].startswith("⏳ Updating · 0/4\n")
    and loud[-1] == "*Update Result:* 4 updated")

# ═════ 8. a scheduled pass over two hosts is one status message ═══════
import scheduler as _sched                                   # noqa: E402
import weekly_report as _wr                                  # noqa: E402
import notify_retry as _nr                                   # noqa: E402

_BASE = datetime(2026, 11, 20, 3, 0, 0)


def run_pass(x):
    clk = {"t": 1000.0}

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return _BASE + timedelta(seconds=clk["t"] - 1000.0)

    s = _sched.Scheduler(x.cfg, x.reg.local.checker, x.bot, engine=x.eng)
    s._checkers = lambda: x.reg.checkers()

    def fake_sleep(sec):
        clk["t"] += sec
        s.running = False

    saved = (_sched.time, _wr.maybe_send_weekly_report, _nr.flush,
             _sched.datetime)
    _sched.datetime = _Clock
    _sched.time = types.SimpleNamespace(
        monotonic=lambda: clk["t"], sleep=fake_sleep, time=lambda: clk["t"])
    _wr.maybe_send_weekly_report = lambda *a, **k: False
    _nr.flush = lambda *a, **k: (0, 0)
    s.running = True

    def _round_and_pass():
        # The pass runs on a worker thread of its own; the loop's one
        # round is over before it is.
        s._run()
        worker = getattr(s, "_worker", None)
        if worker is not None:
            worker.join(30)
            if worker.is_alive():
                raise RuntimeError("the scheduled pass did not end")
    try:
        ok, err = attempt(quiet, _round_and_pass)
        settle(x.eng)
    finally:
        (_sched.time, _wr.maybe_send_weekly_report, _nr.flush,
         _sched.datetime) = saved
    return ok


NINE = SIX + [("nas", n) for n in ("web", "backup", "photos")]
x = build(NINE)
x.cfg.cron_schedule = "* * * * *"
x.cfg.auto_update_all = True
x.cfg.auto_selfupdate = False
x.cfg.auto_cleanup = False
x.cfg.monitor_enabled = False
x.w.found = {"local": entries(SIX), "nas": entries(NINE[6:])}
_seen = {}
for _k in (("local", "db"), ("nas", "backup")):
    x.w.during[_k] = (lambda _k=_k: _seen.update(
        {_k: x.tg.text_of(x.tg.sends()[0][0]) or ""}))
ok = run_pass(x)
loud = x.tg.loud()
_final = x.tg.text_of(x.tg.sends()[0][0]) if x.tg.sends() else ""
checks["a scheduled pass over nine containers on two hosts notifies "
       "twice in Telegram: the opening and one closing line"] = (
    ok and len(x.w.order) == 9 and len(loud) == 2
    and loud[0].startswith("⚡ Auto-updating 6 container(s)")
    and loud[1] == "⚡ Auto-update complete: 9 updated")
checks["…its status message ends with the lines of both hosts, grouped"] = (
    _final.startswith("⚡ Auto-update complete: 9 updated\n\n🖥 `local`\n"
                      "✅ `web`: updated")
    and "\n🖥 `nas`\n✅ `web`: updated\n✅ `backup`: updated\n"
        "✅ `photos`: updated" in _final)
checks["…while the first host runs, its status names that host"] = (
    _seen.get(("local", "db"), "").startswith(
        "⚡ Auto-updating · 1/6 · `local`\n\n✅ `web`: updated"))
checks["…the next host's batch joins it, counted on: 7/9, lines grouped"] = (
    _seen.get(("nas", "backup"), "").startswith(
        "⚡ Auto-updating · 7/9\n\n🖥 `local`\n✅ `web`: updated"))
checks["…the other channels still get each host's opening and closing "
       "line, as before"] = (
    x.pl.texts == [
        "⚡ Auto-updating 6 container(s): `web`, `db`, `cache`, `proxy`, "
        "`media`, `auth`",
        "⚡ Auto-update complete: 6 updated",
        "⚡ Auto-updating 3 container(s): `web` @nas, `backup` @nas, "
        "`photos` @nas",
        "⚡ Auto-update complete: 3 updated"]
    and len(x.pl.cards) == 9)

# A pass over two hosts of which only one has anything to auto-update:
# one section, and the closing heading names that host.
x = build(NINE)
x.cfg.cron_schedule = "* * * * *"
x.cfg.auto_update_all = True
x.cfg.auto_selfupdate = False
x.cfg.auto_cleanup = False
x.cfg.monitor_enabled = False
x.w.found = {"local": [], "nas": entries(NINE[6:])}
ok = run_pass(x)
_final = x.tg.text_of(x.tg.sends()[0][0]) if x.tg.sends() else ""
checks["a pass over two hosts where one auto-updates names it in the "
       "closing heading"] = (
    ok and x.tg.loud()[-1:] == [
        x.bot.t("autoupdate_done_on", host="nas") + " 3 updated"]
    and _final.startswith(x.bot.t("autoupdate_done_on", host="nas")
                          + " 3 updated\n\n✅ `web`: updated")
    and "🖥 `" not in _final)

x = build(SIX[:3], hosts=["local"], multi=False)
x.cfg.cron_schedule = "* * * * *"
x.cfg.auto_update_all = True
x.cfg.auto_selfupdate = False
x.cfg.auto_cleanup = False
x.cfg.monitor_enabled = False
x.w.found = {"local": entries(SIX[:3])}
ok = run_pass(x)
checks["…a single-host pass reads as before"] = (
    ok and x.tg.loud()[-1:] == ["⚡ Auto-update complete: 3 updated"]
    and len(x.tg.loud()) == 2)

# The last container of a pass fails: its line is not a message of its
# own, the closing line carries it (06.12.2026).
x = build(SIX[:3], hosts=["local"], multi=False)
x.cfg.cron_schedule = "* * * * *"
x.cfg.auto_update_all = True
x.cfg.auto_selfupdate = False
x.cfg.auto_cleanup = False
x.cfg.monitor_enabled = False
x.w.found = {"local": entries(SIX[:3])}
x.w.fail["cache"] = "pull failed"
ok = run_pass(x)
checks["a single-host pass whose last container fails notifies twice, "
       "the closing line carrying the failure"] = (
    ok and len(x.tg.loud()) == 2
    and x.tg.loud()[-1].startswith("⚡ Auto-update complete: 2 updated · 1 failed")
    and "❌ `cache`: pull failed" in x.tg.loud()[-1])

x = build(NINE)
x.cfg.cron_schedule = "* * * * *"
x.cfg.auto_update_all = True
x.cfg.auto_selfupdate = False
x.cfg.auto_cleanup = False
x.cfg.monitor_enabled = False
x.w.found = {"local": entries(SIX), "nas": entries(NINE[6:])}
x.w.fail["photos"] = "pull failed"
ok = run_pass(x)
checks["a pass over two hosts whose last container fails: two messages "
       "that notify, the closing line carries the failure"] = (
    ok and len(x.tg.loud()) == 2
    and "1 failed" in x.tg.loud()[-1]
    and "❌ `photos` @nas: pull failed" in x.tg.loud()[-1])

# The last container of the FIRST host fails and a second host is still to
# be checked: the closing line comes only after that check, which can take
# minutes over SSH, so the failure is said before the second host's check
# starts (measured on b55b293: it was held until then).
x = build(NINE)
x.cfg.cron_schedule = "* * * * *"
x.cfg.auto_update_all = True
x.cfg.auto_selfupdate = False
x.cfg.auto_cleanup = False
x.cfg.monitor_enabled = False
x.w.found = {"local": entries(SIX), "nas": entries(NINE[6:])}
_last_local = SIX[-1][1]
x.w.fail[_last_local] = "pull failed"
_at_nas = []
x.w.at_check = {"nas": lambda: _at_nas.append(list(x.tg.loud()))}
ok = run_pass(x)
checks["a pass over two hosts: a failure on the first host's last "
       "container is said before the second host is checked"] = (
    ok and len(_at_nas) == 1
    and any(f"❌ `{_last_local}`: pull failed" in m for m in _at_nas[0]))
_head_a = "⚡ Auto-update complete · `local`: 5 updated · 1 failed"
checks["…as one message under that host's own closing line"] = (
    ok and len(_at_nas) == 1
    and f"{_head_a}\n❌ `{_last_local}`: pull failed" in _at_nas[0]
    and f"❌ `{_last_local}`: pull failed" not in _at_nas[0])
checks["…and the pass's closing line, after the second host, is the "
       "plain count"] = (
    x.tg.loud()[-1] == "⚡ Auto-update complete: 8 updated · 1 failed")
checks["…and not said a second time in the closing line"] = (
    sum(f"❌ `{_last_local}`" in t for _i, t, _l in x.tg.sends()) == 1
    and f"❌ `{_last_local}`" not in x.tg.loud()[-1])

# The other direction: nothing failed on the first host, so nothing is said
# for it before the second host's check (its result is in the closing line).
x = build(NINE)
x.cfg.cron_schedule = "* * * * *"
x.cfg.auto_update_all = True
x.cfg.auto_selfupdate = False
x.cfg.auto_cleanup = False
x.cfg.monitor_enabled = False
x.w.found = {"local": entries(SIX), "nas": entries(NINE[6:])}
_at_nas = []
x.w.at_check = {"nas": lambda: _at_nas.append(list(x.tg.loud()))}
ok = run_pass(x)
checks["a pass over two hosts with no failure on the first: nothing is "
       "said for it before the second host's check"] = (
    ok and len(_at_nas) == 1 and len(_at_nas[0]) == 1)

# The first host's last container fails, no second host has anything to
# do: the failure is said once (a host follows, so under its own line).
x = build(NINE)
x.cfg.cron_schedule = "* * * * *"
x.cfg.auto_update_all = True
x.cfg.auto_selfupdate = False
x.cfg.auto_cleanup = False
x.cfg.monitor_enabled = False
x.w.found = {"local": entries(SIX), "nas": []}
x.w.fail[SIX[-1][1]] = "pull failed"
ok = run_pass(x)
checks["a failure on a host that another host follows is said once, "
       "even when that host has nothing to update"] = (
    ok and sum(f"❌ `{SIX[-1][1]}`" in t for _i, t, _l in x.tg.sends()) == 1)

# The same pass, counted by closing lines: the held failure went out
# under the host's closing line, and the pass's own closing line at its
# end is the same line again when no other host had anything to do
# (measured on 974813e: two messages that notify, word for word).
_closing = "⚡ Auto-update complete · `local`: 5 updated · 1 failed"
x = build(NINE)
x.cfg.cron_schedule = "* * * * *"
x.cfg.auto_update_all = True
x.cfg.auto_selfupdate = False
x.cfg.auto_cleanup = False
x.cfg.monitor_enabled = False
x.w.found = {"local": entries(SIX), "nas": []}
x.w.fail[SIX[-1][1]] = "pull failed"
ok = run_pass(x)
_final = x.tg.text_of(x.tg.sends()[0][0]) if x.tg.sends() else ""
checks["a host's closing line already said with its failure is not "
       "sent a second time at the end of the pass"] = (
    ok and sum(t.startswith(_closing) for t in x.tg.loud()) == 1)
checks["…and the status message still ends with the whole result"] = (
    _final.startswith(_closing + "\n\n✅ `web`: updated")
    and f"❌ `{SIX[-1][1]}`: pull failed" in _final)

# The other direction: nothing was said for the host before its closing
# (no failure), so the pass's closing line is the only one.
x = build(NINE)
x.cfg.cron_schedule = "* * * * *"
x.cfg.auto_update_all = True
x.cfg.auto_selfupdate = False
x.cfg.auto_cleanup = False
x.cfg.monitor_enabled = False
x.w.found = {"local": entries(SIX), "nas": []}
ok = run_pass(x)
checks["…with no failure to say before it, the pass's closing line is "
       "still sent, once"] = (
    ok and x.tg.loud()[-1:] == [
        "⚡ Auto-update complete · `local`: 6 updated"]
    and sum("Auto-update complete" in t for t in x.tg.loud()) == 1)

# The deferred check after a self-update restart walks the hosts too.
x = build(NINE)
x.cfg.auto_update_all = True
x.w.found = {"local": entries(SIX), "nas": entries(NINE[6:])}
with open(x.cfg.deferred_check_file, "w", encoding="utf-8") as fh:
    json.dump({"trigger_time": datetime.now().isoformat()}, fh)
_started = []


class _Thread(threading.Thread):
    def start(self):
        _started.append(self)
        super().start()


s = _sched.Scheduler(x.cfg, x.reg.local.checker, x.bot, engine=x.eng)
s._checkers = lambda: x.reg.checkers()
_saved = (_sched.threading, _sched.time)
_sched.threading = types.SimpleNamespace(Thread=_Thread)
_sched.time = types.SimpleNamespace(sleep=lambda sec: None,
                                    monotonic=time.monotonic, time=time.time)
try:
    _ok, _e = attempt(quiet, s._resume_deferred_check)
    for _t in _started:
        _t.join(10)
    settle(x.eng)
finally:
    _sched.threading, _sched.time = _saved
loud = x.tg.loud()
checks["the deferred check after a restart is one status message over "
       "both hosts too"] = (
    _ok and len(_started) == 1 and len(x.w.order) == 9 and len(loud) == 3
    and loud[1].startswith("⚡ Auto-updating 6 container(s)")
    and loud[2] == "⚡ Auto-update complete: 9 updated")

# The words in another language: German, as the other fifteen are
# checked for their placeholders by test_lang_parity.
from i18n import get_translator as _gt                       # noqa: E402
import update_engine as _ue                                  # noqa: E402
x = build(SIX)
_ok, _e = attempt(lambda: (_ue._note_job(x.eng, "web", 1, 6),
                           x.eng.job_words("local", _gt("de")))[1])
checks["the job's words are German in German"] = (
    _ok and _e == "Läuft gerade · `local`: `web`, 1/6, danach 5 weitere."
    and _gt("de")("update_queued_after", name="db", pos=1).startswith(
        "🕒 `db` im Anschluss eingereiht — Platz 1."))

checks["no tap or request in the middle of an update raised"] = (
    HOOK_ERRORS == [])
checks["no thread died on the way"] = THREAD_ERRORS == []

# ── verdict ────────────────────────────────────────────────────────────
sys.stdout = _OUT
print("UX6 — a queued answer names what runs; a result names its host")
failed = 0
for name, ok in checks.items():
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    failed += not ok
print(f"{len(checks) - failed}/{len(checks)} passed")
sys.exit(1 if failed else 0)
