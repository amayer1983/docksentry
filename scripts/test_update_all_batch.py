#!/usr/bin/env python3
"""The queue: a second "Update all", a group's head before its member,
and "Update all" waiting out the cooldown.

Three things, each driven on the real engine with only the environment
replaced (the clock, the daemon, the group list).

1. While a batch holds its claim the engine knows the batch's keys. A
   second "Update all" for keys that are all in it is answered once,
   "this batch is already running", instead of one line per container
   (and nothing is queued behind a batch that already has them). Keys
   that are not in the batch are queued as before.
2. A member that is queued before its group's head goes behind the head
   when the head is queued later on the same host. Nothing else changes
   its place.
3. "Update all" (a batch that is not the scheduled pass) waits for the
   cooldown after the last recreate on a host before its first entry
   there, with the same rule a single update has. The scheduled pass
   does not, and neither does another host.
"""
import os
import sys
import tempfile
import threading
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from i18n import get_translator  # noqa: E402
from update_engine import HostLocks, UpdateEngine  # noqa: E402

checks = {}


def engine(groups=None):
    e = UpdateEngine.__new__(UpdateEngine)
    e._update_queue = []
    e._queued_at = {}
    e._update_queue_lock = threading.Lock()
    e._update_lock = HostLocks()
    e._queued_selfupdate = None
    e._swap_in_flight = False
    e._updating = {}
    e.store = types.SimpleNamespace(
        get_groups=lambda: dict(groups or {}),
        get_cooldown=lambda name: 0)
    e.config = types.SimpleNamespace(disk_warn_auto_cleanup=False)
    # Nothing is pinned: no host is asked, as on a busy lock.
    e._checker_for_key = lambda key: None
    e.kick_drain = lambda **kw: None
    return e


def answers(outcomes):
    return [(k, a) for k, a, _p in outcomes]


# ── 1. a second "Update all" while a batch runs ──────────────────────
e = engine()
claimed, _ = e.claim_or_queue_many(["a", "b", "c"])
checks["the first 'Update all' claims the lock"] = claimed is True
e._updating = {"a": "2"}          # what the batch marks while it works
claimed2, out = e.claim_or_queue_many(["a", "b", "c"])
checks["a second one is not claimed"] = claimed2 is False
checks["…it is answered as one batch, every key the same way"] = (
    {a for _k, a in answers(out)} == {"update_batch_running"})
checks["…and nothing is queued behind the batch that has them"] = (
    e._update_queue == [])
checks["…a request for only some of them is queued as before (Q16i)"] = (
    {a for _k, a in answers(e.claim_or_queue_many(["b", "c"])[1])}
    == {"update_queued"} and e._update_queue == ["b", "c"])
e.drop_queued_updates()

# What each connection says to it: one answer, not one per container.
import telegram_bot  # noqa: E402
import discord_bot  # noqa: E402

bot = telegram_bot.TelegramBot.__new__(telegram_bot.TelegramBot)
bot.t = get_translator("en")
bot.engine = e
said = telegram_bot.TelegramBot._queued_answer(bot, out)
checks["Telegram says it in one line"] = (
    "\n" not in said and "already running" in said.lower())
_D = type("_D", (discord_bot.DiscordBot,),
          {"t": property(lambda self: get_translator("en"))})
dbot = _D.__new__(_D)
dbot._result_where = lambda: "where the result shows up"
dbot.engine = e
lines = discord_bot.DiscordBot._queued_lines(
    dbot, out, {k: k for k, _a, _p in out})
checks["Discord says it in one line"] = (
    len(lines) == 1 and "already running" in lines[0].lower())

# The counter-direction: a key that is not in the batch is queued.
_c, out2 = e.claim_or_queue_many(["a", "b", "c", "d"])
got = dict(answers(out2))
checks["a request with a key outside the batch is queued as before"] = (
    got.get("d") == "update_queued" and e._update_queue == ["b", "c", "d"])
checks["…and the one inside is answered for itself, as before"] = (
    got.get("a") == "update_same_running")

# In a stop the rest of the batch goes with the process: the stop's own
# answer, not "already running".
import selfupdate  # noqa: E402
e = engine()
e.claim_or_queue_many(["a", "b", "c"])
e._updating = {"a": "2"}
selfupdate.stopping.set()
try:
    _c5, out5 = e.claim_or_queue_many(["a", "b", "c"])
finally:
    selfupdate.stopping.clear()
checks["a second 'Update all' in a stop gets the stop's answer"] = (
    dict(answers(out5)) == {"a": "update_same_running",
                            "b": "update_refused_stopping",
                            "c": "update_refused_stopping"})

# In a swap (the helper is launched, this process is about to be stopped)
# the same: the queue's own refusal, not "already running", and nothing
# is queued.
e = engine()
e.claim_or_queue_many(["a", "b", "c"])
e._updating = {"a": "2"}
e._swap_in_flight = True
_c6, out6 = e.claim_or_queue_many(["a", "b", "c"])
checks["a second 'Update all' in a swap gets the swap's answer"] = (
    dict(answers(out6)) == {"a": "update_same_running",
                            "b": "update_refused_selfupdate",
                            "c": "update_refused_selfupdate"})
checks["…and nothing is queued behind it"] = e._update_queue == []

# A batch of one is not a batch: a second tap on that container is the
# same one, as it has always been told.
e = engine()
e.claim_or_queue_many(["solo"])
e._updating = {"solo": "2"}
checks["a request of one container keeps its own answer"] = (
    answers(e.claim_or_queue_many(["solo"])[1])
    == [("solo", "update_same_running")])

# The batch ends: its keys are forgotten with the claim.
e = engine()
e.claim_or_queue_many(["a", "b"])
e.release_update(keys=["a", "b"], after=lambda: None)
c3, _ = e.claim_or_queue_many(["a", "b"])
checks["after the release a new 'Update all' claims again"] = c3 is True
e.release_update(keys=["a", "b"], after=lambda: None)
e.claim_update(keys=["a"])                    # a tap holds the host now
_c4, out4 = e.claim_or_queue_many(["a", "b"])
checks["a finished batch is not 'already running' for the next holder"] = (
    "update_batch_running" not in {a for _k, a in answers(out4)})

# ── 2. a queued member goes behind the head queued later ─────────────
G = {"g": {"name": "G", "containers": ["web", "db"], "wait_seconds": 0}}
e = engine(G)
e.enqueue_update("db")
e.enqueue_update("other")
pos = e.enqueue_update("web")
checks["the head queued later runs before its member"] = (
    e._update_queue.index("web") < e._update_queue.index("db"))
checks["…the member right behind it, the rest where it was"] = (
    e._update_queue == ["other", "web", "db"])
checks["…and the head is told the place it really has"] = pos == 2

e = engine(G)
r = e.enqueue_updates(["web"]) if e.enqueue_update("db") else None
checks["the same for a request (one key)"] = (
    e._update_queue == ["web", "db"] and r == {"web": 1})

e = engine(G)
e.enqueue_update("db")
e.enqueue_update("x")
r = e.enqueue_updates(["web", "y"])
checks["…and a request with the head and others"] = (
    e._update_queue == ["x", "web", "db", "y"] and r == {"web": 2, "y": 4})

# Counter-directions: nothing else changes its place.
e = engine(G)
for k in ("p", "q", "web", "r", "db"):
    e.enqueue_update(k)
checks["head first, member later: order kept"] = (
    e._update_queue == ["p", "q", "web", "r", "db"])
e = engine(G)
for k in ("p", "q", "r"):
    e.enqueue_update(k)
checks["unrelated keys keep their order"] = e._update_queue == ["p", "q", "r"]
e = engine(G)
for k in ("db", "p", "q"):
    e.enqueue_update(k)
checks["a member alone is not moved"] = e._update_queue == ["db", "p", "q"]
e = engine(G)
e.enqueue_update("db")
e.enqueue_update("web")
checks["a repeat of a queued key stays where it is"] = (
    e.enqueue_update("db") == 0 and e._update_queue == ["web", "db"])
G3 = {"g": {"name": "G", "containers": ["web", "app", "db"],
            "wait_seconds": 0}}
e = engine(G3)
for k in ("db", "app", "x"):
    e.enqueue_update(k)
e.enqueue_update("web")
checks["a group of three: the head goes before both, order kept"] = (
    e._update_queue == ["x", "web", "app", "db"])
# A queued member of another group is not moved behind this head.
GG = {"g1": {"name": "G1", "containers": ["web", "db"], "wait_seconds": 0},
      "g2": {"name": "G2", "containers": ["api", "cache"],
             "wait_seconds": 0}}
e = engine(GG)
e.enqueue_update("cache")
e.enqueue_update("web")
checks["a member of another group is not moved behind the head"] = (
    e._update_queue == ["cache", "web"])
# Another host's container of the same name is another container.
e = engine(G)
e.enqueue_update("nas/db")
e.enqueue_update("web")
checks["a member on another host is not moved"] = (
    e._update_queue == ["nas/db", "web"])
# A group list that cannot be read changes nothing.
e = engine(G)
e.store = types.SimpleNamespace(
    get_groups=lambda: (_ for _ in ()).throw(OSError("unreadable")),
    get_cooldown=lambda n: 0)
e.enqueue_update("db")
checks["an unreadable group list leaves the queue as it was"] = (
    e.enqueue_update("web") == 2 and e._update_queue == ["db", "web"])


# ── 3. "Update all" waits for the cooldown ───────────────────────────
def batch(entries, *, auto, last=None, cooldown=30, now=5.0, ask=True,
          first_cooldown=False, pin_in_wait=None, held=None, updated=None):
    """`ask` is "Update all" asking for the wait (`wait_cooldown`). A
    tree that does not know the argument gives `None` for the sleeps:
    red, not a traceback."""
    clock = [now]
    sleeps = []
    pinned = set()

    class _Updater:
        def _get_pinned(self):
            return pinned

        def netns_target_name(self, name):
            return None

        def label_bool(self, labels, key):
            return None

        def get_container_labels(self, name):
            return {}

        def update_container(self, name, image, **k):
            if updated is not None:
                updated.append(name)
            return True, "ok"

    b = UpdateEngine.__new__(UpdateEngine)
    b._update_lock = threading.Lock()
    b._queued_selfupdate = None
    b._swap_in_flight = False
    b.config = types.SimpleNamespace(
        pending_file=os.path.join(tempfile.mkdtemp(), "p.json"))
    b.store = types.SimpleNamespace(
        get_groups=lambda: {},
        get_ask_before_major=lambda: [],
        get_cooldown=lambda name: (
            cooldown if name == "tapped" or (
                first_cooldown and name == "one") else 0))
    b.notifier = None
    b.t = get_translator("en")
    b.send_message = lambda *a, **k: None
    b._enrich_with_source_url = lambda u: None
    b._display_name = lambda u: u["name"]
    b._maybe_cooldown = lambda *a, **k: None
    b.mark_updating = lambda *a, **k: None
    b.clear_updating = lambda *a, **k: None
    b._remove_from_pending = lambda names: None
    b._clock = lambda: clock[0]

    def sleep(s):
        sleeps.append(s)
        clock[0] += s
        if pin_in_wait:
            pinned.add(pin_in_wait)
    b._sleep = sleep
    if last is not None:
        b._last_recreate = {last: (last, None, "tapped", 0.0)}
    try:
        got = UpdateEngine._process_update_batch(
            b, entries, _Updater(), auto=auto, held=held,
            **({"wait_cooldown": True} if ask else {}))
    except TypeError:
        return None, b
    b.result_lines = list(got[0])
    return sleeps, b


E = [{"name": "one", "image": "i"}, {"name": "two", "image": "i"}]
s, _b = batch([dict(u) for u in E], auto=False, last="local")
checks["'Update all' 5 s after a recreate waits the rest of the cooldown"] = (
    s == [25.0])
# The first entry has a cooldown of its own, so a second wait would be
# there to take if the once-per-host rule were gone.
s, _b = batch([dict(u) for u in E], auto=False, last="local",
              first_cooldown=True)
checks["…once, before its first entry on that host, not again"] = (
    s == [25.0])
# A pin set during the wait holds the entry, as for a single update.
_held, _up = {}, []
s, _b = batch([dict(u) for u in E], auto=False, last="local",
              pin_in_wait="one", held=_held, updated=_up)
checks["a pin set during the wait keeps that entry back"] = (
    _up == ["two"] and _held == {("local", "one"): "pinned"})
checks["…and the held entry has its line in the batch's result, the other "
       "its own"] = (
    len(_b0 := _b.result_lines) == 2
    and "one" in _b0[0] and "pinned" in _b0[0].lower()
    and "two" in _b0[1] and _b0[1].startswith("✅"))
s, _b = batch([dict(u) for u in E], auto=False, last="local", now=40.0)
checks["…and not at all when the cooldown is over"] = s == []
s, _b = batch([dict(u) for u in E], auto=False, last="nas")
checks["on another host it does not wait"] = s == []
s, _b = batch([dict(u, host="nas") for u in E], auto=False, last="local")
checks["…also when the entries are that other host's"] = s == []
s, _b = batch([dict(u) for u in E], auto=True, last="local")
checks["the scheduled pass does not wait"] = s == []
s, _b = batch([dict(u) for u in E], auto=True, last="local", ask=False)
checks["…whether or not it is asked"] = s == []
s, _b = batch([dict(u) for u in E], auto=False, last="local", ask=False)
checks["a single tap and the drain, which ask for nothing, wait as before"] = (
    s == [])
s, _b = batch([dict(u) for u in E], auto=False)
checks["nothing recreated before: nothing to wait for"] = s == []

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
