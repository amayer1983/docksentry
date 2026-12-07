#!/usr/bin/env python3
"""A held container is answered with its pin, not with "not in the list"
(UX8).

My live test on 22.11.2026: I pinned a container after its notification,
the next check took it off the pending list (a check leaves pinned
containers out), and a tap on its old button said "⚠️ Container `web`
not in update list." True, but the pin is the reason, and the answer
did not say so. Now a tap on a container that is no longer pending
looks for a pin, an `EXCLUDE_CONTAINERS` match or a label first and says
that one; only a container held by nothing still gets "not in update
list".

And nothing announces an update that will not happen. A tap on a
container that is still pending but pinned said "⏳ Updating `web`..."
and right after it "📌 `web`: pinned — not updated." (two messages, both
notify). "Update all" over a list where every container is held opened
its status message with all of them waiting ("⏳ Updating · 0/2") and
closed with a bare "*Update Result:*" — two notifications for nothing
that ran. Now the tap says only the pin, and "Update all" with every
entry held sends one message: the result heading and the held lines. A
batch where something does run opens its status as before.

Measured on aa9ab0b with this file's fixture before the change (the
same calls, printed): the old sends are quoted in the checks below.

Driven on a real `TelegramBot` with its real `send_message`, a real
`UpdateEngine` with its real `claim_or_queue`, `run_keys`, `held_back`
and batch, and the real pending file. Stand-ins replace the
environment only: Telegram's HTTP API, a checker per host (pins,
labels, `update_container` recording what ran). The fixture is the one
of scripts/test_queue_progress.py, trimmed; that procedure runs its
checks when it is imported.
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

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

checks = {}
_OUT = sys.stdout
THREAD_ERRORS = []
threading.excepthook = lambda a: THREAD_ERRORS.append(
    f"{a.thread.name if a.thread else '?'}: {a.exc_type.__name__}: "
    f"{a.exc_value}")


def attempt(fn, *a, **kw):
    """`(True, result)` or `(False, exception)`: old code is a red line,
    not a traceback."""
    try:
        return True, fn(*a, **kw)
    except Exception as e:                                  # noqa: BLE001
        return False, e


# ── the world ──────────────────────────────────────────────────────────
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
        """The text of every message sent, in order."""
        with self.lock:
            return [d.get("text", "") for m, d, _kw in self.calls
                    if m == "sendMessage"]

    def edits(self):
        with self.lock:
            return [d.get("text", "") for m, d, _kw in self.calls
                    if m == "editMessageText"]


class Checker:
    def __init__(self, host, world):
        self.host = host
        self.world = world
        self.backend = types.SimpleNamespace(name=host)

    def netns_target_name(self, name):
        return None

    def _get_pinned(self):
        return list(self.world.pinned.get(self.host, ()))

    def get_container_labels(self, name):
        self.world.label_reads.append((self.host, name))
        return dict(self.world.labels.get((self.host, name), {}))

    def update_container(self, name, image, **kw):
        self.world.order.append((self.host, name))
        return True, "updated"

    def check_all(self):
        return []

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
    def __init__(self, hosts, multi):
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
        self.pinned = {}
        self.labels = {}
        self.label_reads = []


def build(pending, *, multi=False):
    """A bot over `pending` `[(host, name)]`; local alone unless
    `multi`, then local and nas."""
    from config import Config
    from container_store import ContainerStore
    from update_engine import UpdateEngine
    from telegram_bot import TelegramBot
    tmp = tempfile.mkdtemp(prefix="ux8-")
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
    names = ["local", "nas"] if multi else ["local"]
    reg = Registry([Host(h, Checker(h, world)) for h in names], multi)
    eng = UpdateEngine(config, store, hosts=reg, sleep=lambda s: None)
    eng._clock = lambda: 1000.0
    eng._enrich_with_source_url = lambda us: None
    bot = TelegramBot(config, store, eng, hosts=reg)
    bot._enrich_with_source_url = lambda us: None
    tg = Telegram()
    bot.api_call = tg
    bot.notifier = None
    with open(config.pending_file, "w", encoding="utf-8") as fh:
        json.dump(entries(pending), fh)
    return types.SimpleNamespace(bot=bot, eng=eng, w=world, tg=tg, reg=reg,
                                 cfg=config)


def entries(pairs):
    return [{"name": n, "image": f"{n}:2", "host": h} for h, n in pairs]


def pending_now(x):
    with open(x.cfg.pending_file, encoding="utf-8") as fh:
        return [(u.get("host"), u["name"]) for u in json.load(fh)]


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


def tap(x, key):
    ok, err = attempt(quiet, x.bot._run_single_update,
                      x.reg.local.checker, key)
    return ok and settle(x.eng)


def update_all(x, pairs):
    ok, err = attempt(quiet, x.bot.run_updates, x.reg.local.checker,
                      updates=entries(pairs))
    return ok and settle(x.eng)


# ═════ 1. a tap on a container that is no longer pending ══════════════
# Old (aa9ab0b): '⚠️ Container `web` not in update list.' for all four.
x = build([("local", "db")])
x.w.pinned["local"] = ["web"]
ok = tap(x, "web")
checks["a tap on a pinned container that left the list says it is "
       "pinned"] = ok and x.tg.sends() == ["📌 `web`: pinned — not updated."]

x = build([("local", "db")])
x.cfg.exclude_containers = ["web"]
ok = tap(x, "web")
checks["…an excluded one says it is excluded"] = (
    ok and x.tg.sends() == ["🚫 `web`: excluded from updates — not updated."])

x = build([("local", "db")])
x.w.labels[("local", "web")] = {"docksentry.pin": "true"}
ok = tap(x, "web")
checks["…one pinned by a label names the label"] = (
    ok and x.tg.sends() == [
        "📌 `web`: has a `docksentry.pin` label — not updated."])

x = build([("local", "db")], multi=True)
x.w.pinned["nas"] = ["web"]
ok = tap(x, "nas/web")
checks["…on another host too, with the host in the name"] = (
    ok and x.tg.sends() == ["📌 `web @nas`: pinned — not updated."])

x = build([("local", "db")])
ok = tap(x, "web")
checks["a container held by nothing still gets 'not in update list'"] = (
    ok and x.tg.sends() == ["⚠️ Container `web` not in update list."])

x = build([("local", "db")])
x.w.pinned["local"] = ["web"]
tap(x, "web")
checks["…and none of them updates anything or touches the list"] = (
    x.w.order == [] and pending_now(x) == [("local", "db")])

# A host nobody manages is not asked: Telegram's checker for it is the
# local one, and the local `web` is pinned, not that host's.
x = build([("local", "db")], multi=True)
x.w.pinned["local"] = ["web"]
ok = tap(x, "gone/web")
checks["a tap for a host that is not managed is not answered with the "
       "local pin"] = (
    ok and x.tg.sends() == ["⚠️ Container `web @gone` not in update list."])

# The label read on the way to the answer: a CLI that is gone raises
# OSError past `get_container_labels`' own guard. The answer is the old
# one, and the tap's thread lives.
x = build([("local", "db")])


def _labels_raise(name):
    raise FileNotFoundError("docker")


x.reg.local.checker.get_container_labels = _labels_raise
_errs = len(THREAD_ERRORS)
ok = tap(x, "web")
checks["a label read that raises leaves the answer at 'not in update "
       "list', and the tap's thread lives"] = (
    ok and x.tg.sends() == ["⚠️ Container `web` not in update list."]
    and len(THREAD_ERRORS) == _errs)

# What `run_keys` hands back (its docstring): the held answer replaces
# "not_pending" for a pin, an exclusion or a label, and for nothing
# else — an unreadable pin list is said before the claim by everyone
# who taps, so here it is still "not pending".
from update_checker import EVERYTHING_PINNED                 # noqa: E402
x = build([("local", "db")])
_ok, _r = attempt(quiet, x.eng.run_keys, ["web"],
                  checker_for=lambda k: x.reg.local.checker)
x2 = build([("local", "db")])
x2.reg.local.checker._get_pinned = lambda: EVERYTHING_PINNED
_ok2, _r2 = attempt(quiet, x2.eng.run_keys, ["web"],
                    checker_for=lambda k: x2.reg.local.checker)
checks["run_keys: a key held by nothing, or with an unreadable pin list, "
       "is still 'not_pending'"] = (
    _ok and _ok2 and _r[0] == [("web", None, None, "not_pending", None)]
    and _r2[0] == [("web", None, None, "not_pending", None)])

# ═════ 2. a tap on a pending container that is held ═══════════════════
# Old: '⏳ Updating `web`...' then '📌 `web`: pinned — not updated.'
x = build([("local", "web"), ("local", "db")])
x.w.pinned["local"] = ["web"]
ok = tap(x, "web")
checks["a tap on a pinned pending container says the pin and nothing "
       "else: no 'Updating …' first"] = (
    ok and x.tg.sends() == ["📌 `web`: pinned — not updated."])
checks["…nothing ran and its entry stays on the list"] = (
    x.w.order == [] and pending_now(x) == [("local", "web"),
                                           ("local", "db")])

x = build([("local", "web"), ("local", "db")])
x.cfg.exclude_containers = ["web"]
ok = tap(x, "web")
checks["…an excluded one the same, with its own words"] = (
    ok and x.tg.sends() == ["🚫 `web`: excluded from updates — not updated."])

# A label is read once the update is about to run, as before (Q16g); a
# tap held by one still says "Updating …" first, and the pin after it.
x = build([("local", "web")])
x.w.labels[("local", "web")] = {"docksentry.pin": "true"}
ok = tap(x, "web")
checks["a pending container held only by a label is still caught before "
       "its update"] = (
    ok and x.w.order == []
    and x.tg.sends()[-1:] == [
        "📌 `web`: has a `docksentry.pin` label — not updated."])

x = build([("local", "web"), ("local", "db")])
ok = tap(x, "web")
checks["a tap on a container that is not held still says 'Updating …' "
       "and updates it"] = (
    ok and x.tg.sends()[:1] == ["⏳ Updating `web`..."]
    and x.w.order == [("local", "web")])
checks["…and its labels are read once, by the batch: the question before "
       "'Updating …' asks no host"] = x.w.label_reads == [("local", "web")]

# ═════ 3. "Update all" where every container is held ══════════════════
# Old: '⏳ Updating · 0/2\n\n· `web`\n· `db`', then '*Update Result:*'.
x = build([("local", "web"), ("local", "db")])
x.w.pinned["local"] = ["web", "db"]
ok = update_all(x, [("local", "web"), ("local", "db")])
checks["'Update all' with every container pinned sends one message, "
       "the result with the held lines"] = (
    ok and x.tg.sends() == [
        "*Update Result:*\n\n📌 `web`: pinned — not updated.\n"
        "📌 `db`: pinned — not updated."])
checks["…no status opens, so nothing is edited and no 'Updating' "
       "line goes out"] = (
    x.tg.edits() == []
    and not any("Updating" in t for t in x.tg.sends()))
checks["…and both entries stay on the list"] = (
    x.w.order == [] and pending_now(x) == [("local", "web"),
                                           ("local", "db")])

# The tap's toast: what run_updates tells the "Update all" button. Over
# a batch that cannot start it is not "started" (the toast would say
# "Updates are starting..."); measured on 4607a28: decided=['started'].
def _decided_for(pinned):
    x = build([("local", "web"), ("local", "db")])
    x.w.pinned["local"] = pinned
    said = []
    ok, _err = attempt(quiet, x.bot.run_updates, x.reg.local.checker,
                       updates=entries([("local", "web"), ("local", "db")]),
                       decided=said.append)
    return ok and settle(x.eng), said


_ok, _said = _decided_for(["web", "db"])
checks["…and the button's toast is not told it started"] = (
    _ok and len(_said) == 1 and _said != ["started"])
_ok, _said = _decided_for(["web"])
checks["…while a batch with one container to update is"] = (
    _ok and _said == ["started"])

x = build([("local", "web"), ("local", "db")])
x.w.pinned["local"] = ["web"]
x.cfg.exclude_containers = ["db"]
ok = update_all(x, [("local", "web"), ("local", "db")])
checks["…pinned and excluded together count as held too"] = (
    ok and x.tg.sends() == [
        "*Update Result:*\n\n📌 `web`: pinned — not updated.\n"
        "🚫 `db`: excluded from updates — not updated."])

x = build([("local", "web"), ("local", "db")], multi=True)
x.w.pinned["local"] = ["web", "db"]
ok = update_all(x, [("local", "web"), ("local", "db")])
checks["…with several hosts managed, the one message names the host"] = (
    ok and x.tg.sends() == [
        "*Update Result* · `local`:\n\n📌 `web`: pinned — not updated.\n"
        "📌 `db`: pinned — not updated."])

x = build([("local", "web"), ("nas", "db")], multi=True)
x.w.pinned["local"] = ["web"]
x.w.pinned["nas"] = ["db"]
ok = update_all(x, [("local", "web"), ("nas", "db")])
checks["…over two hosts, one message with each host's held lines under "
       "it"] = (
    ok and x.tg.edits() == [] and len(x.tg.sends()) == 1
    and "🖥 `local`" in x.tg.sends()[0] and "🖥 `nas`" in x.tg.sends()[0]
    and "📌 `db`: pinned — not updated." in x.tg.sends()[0])

# A tap queued behind such a batch (here: during its netns snapshot) is
# handed the unopened status, and the drain opens it once something
# runs: the held lines, then the tapped one.
x = build([("local", "web"), ("local", "db"), ("local", "extra")])
x.w.pinned["local"] = ["web", "db"]
_tapped = []


def _snapshot_with_tap(name, x=x):
    if not _tapped:
        _tapped.append(name)
        quiet(x.bot._run_single_update, x.reg.local.checker, "extra")
    return None


x.reg.local.checker.netns_target_name = _snapshot_with_tap
ok = update_all(x, [("local", "web"), ("local", "db")])
_sends = x.tg.sends()
checks["a tap queued behind an all-held batch opens the status when it "
       "runs, under the held lines"] = (
    ok and x.w.order == [("local", "extra")] and len(_sends) == 3
    and _sends[1] == ("⏳ Updating · 2/3\n\n📌 `web`: pinned — not "
                      "updated.\n📌 `db`: pinned — not updated.\n⏳ `extra`")
    and _sends[2] == "*Update Result:* 1 updated")

# A queued tap on a container that is no longer pending, worked off by
# the drain: its labels are read once. The drain asks `held_back` with
# labels first; run_keys' not-pending branch asked again, a second
# inspect on that host (measured on 4607a28: two label reads).
x = build([("local", "db")])
quiet(x.eng.claim_update)
_ok_tap, _e = attempt(quiet, x.bot._run_single_update, x.reg.local.checker,
                      "web")
quiet(x.eng.release_update)
settle(x.eng)
checks["a queued tap on a container that left the list reads its labels "
       "once in the drain"] = (
    _ok_tap and x.w.label_reads == [("local", "web")] and x.w.order == [])

# ═════ 4. "Update all" where something runs: as before ════════════════
x = build([("local", "web"), ("local", "db")])
x.w.pinned["local"] = ["web"]
ok = update_all(x, [("local", "web"), ("local", "db")])
_sends = x.tg.sends()
checks["one container held and one not: the status opens as before"] = (
    ok and len(_sends) == 2
    and _sends[0] == "⏳ Updating · 0/2\n\n· `web`\n· `db`"
    and _sends[1] == "*Update Result:* 1 updated"
    and x.w.order == [("local", "db")])

# A label is no reason to stay quiet up front: it is read only right
# before the update. Every entry pinned by a label opens the status, and
# the batch holds them all as before.
x = build([("local", "web")])
x.w.labels[("local", "web")] = {"docksentry.pin": "true"}
ok = update_all(x, [("local", "web")])
checks["held only by labels, 'Update all' opens its status and holds "
       "them in the batch"] = (
    ok and x.w.order == [] and x.tg.sends()[:1] == [
        "⏳ Updating · 0/1\n\n· `web`"])

# A pin question that raises up front is no reason to be quiet: the
# batch opens as before and its own question fails the entry; the
# closing message carries the failure (it is the last step).
x = build([("local", "web")])


def _question_raises(*a, **k):
    raise RuntimeError("pin question exploded")


x.eng.held_back = _question_raises
ok = update_all(x, [("local", "web")])
checks["a pin question that raises before the batch: the status opens "
       "and the batch says the failure"] = (
    ok and x.tg.sends()[:1] == ["⏳ Updating · 0/1\n\n· `web`"]
    and any(t.startswith("*Update Result:* 1 failed")
            and "❌ `web`: pin question exploded" in t
            for t in x.tg.sends()))

checks["no thread died on the way"] = THREAD_ERRORS == []

# ── verdict ────────────────────────────────────────────────────────────
sys.stdout = _OUT
print("UX8 — a held container is answered with its pin")
failed = 0
for name, ok in checks.items():
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    failed += not ok
print(f"{len(checks) - failed}/{len(checks)} passed")
sys.exit(1 if failed else 0)
