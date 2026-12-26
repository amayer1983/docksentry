#!/usr/bin/env python3
"""stop / start / restart is one implementation, not one per chat.

Both bots carried the same three refusals and the same two CLI calls,
and they had worded one of them differently: a stop refused during an
update said "⏳ Updates in progress — stop refused so it can't interfere
with a running update. Try again once they finish." in Telegram and "An
update is running — `stop` is refused until it finishes." in Discord.
Same event, same second, two answers depending on which app you had
open. Telegram's kept: it says what to do next.

Globs came along with the move. `/stop web*` worked in Telegram and not
in Discord, purely because the matching sat in one front end.

What this pins:
  * the three refusals, in order, each returning its own key
  * "an update is running" is asked per host: `plan` and `act` take a
    question `busy(host)` and ask it for the host of each target, so an
    update on one host refuses a stop there and nowhere else
  * the guards apply to every match of a glob, not just to single names
  * a glob answers once, not once per host, when nothing matches
  * neither front end kept a second copy of any of it
"""
import os
import sys
import types

APP = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, APP)
import lifecycle  # noqa: E402

checks = {}

# The rest drives `busy(host)`. A core that takes one answer for every
# host cannot be asked that, and says so in a line of its own instead of
# a TypeError from the first call below.
import inspect  # noqa: E402
_takes = {f.__name__: sorted(inspect.signature(f).parameters)
          for f in (lifecycle.plan, lifecycle.act)}
checks["plan and act ask `busy(host)` for each target's host, not one "
       "answer for every host"] = all(
    "busy" in v and "update_running" not in v for v in _takes.values())
if not all(checks.values()):
    for k in checks:
        print(f"  FAIL {k}")
        print(f"      → parameters: {_takes}")
    print("FAIL")
    sys.exit(1)


class Checker:
    def __init__(self, *, self_name="docksentry", stop_ok=True,
                 labels=None, boom=False):
        self.self_name = self_name
        self.stop_ok = stop_ok
        self.labels = labels or {}
        self.boom = boom
        self.stopped = []

    def _would_kill_self(self, name):
        return name == self.self_name

    def _stop_container(self, name):
        if not self.stop_ok:
            return False, "daemon said no"
        self.stopped.append(name)
        return True, ""

    def get_container_labels(self, name):
        if self.boom:
            raise RuntimeError("inspect failed")
        return self.labels.get(name, {})

    def label_bool(self, labels, key):
        return labels.get(key)


class Store:
    def __init__(self, protected=()):
        self._p = set(protected)

    def is_protect_stop(self, name):
        return name in self._p


class Backend:
    def __init__(self, names=("web", "web-db", "plex", "docksentry"),
                 rc=0, stderr=""):
        self.names = list(names)
        self.rc = rc
        self.stderr = stderr
        self.calls = []

    def run(self, argv, timeout=None):
        self.calls.append(argv)
        if argv[:1] == ["ps"]:
            return types.SimpleNamespace(
                returncode=0, stdout="\n".join(self.names + ["web_old"]),
                stderr="")
        return types.SimpleNamespace(returncode=self.rc, stdout="",
                                     stderr=self.stderr)


def run(action, partial, *, checker=None, store=None, backend=None,
        busy=None, targets=(None,)):
    checker = checker or Checker()
    store = store or Store()
    backend = backend or Backend()
    return lifecycle.act(action, list(targets),
                         backend_for=lambda h: backend,
                         checker_for=lambda h: checker,
                         store_for=lambda h: store,
                         partial=partial, busy=busy), backend, checker


# ── the happy paths ──────────────────────────────────────────────────
o, be, ck = run("stop", "plex")
checks["stop answers with the stopped key"] = (
    o.replies[0].key == "lifecycle_stopped"
    and o.replies[0].params["name"] == "plex")
checks["…and actually stopped it"] = ck.stopped == ["plex"]
checks["…and counts as a change"] = o.changed

o, be, _ = run("start", "plex")
checks["start shells out to `start`"] = ["start", "plex"] in be.calls
checks["…and says started"] = o.replies[0].key == "lifecycle_started"

o, be, _ = run("restart", "plex")
checks["restart is graceful, with a generous timeout"] = (
    ["restart", "-t", "30", "plex"] in be.calls)
checks["…and says restarted"] = o.replies[0].key == "lifecycle_restarted"

o, _, _ = run("stop", "pl")
checks["a partial name resolves"] = o.replies[0].params["name"] == "plex"

# …and an ambiguous one refuses rather than guessing: `we` is both `web`
# and `web-db`, and picking one of them silently is how you stop the
# wrong container.
o, _, ck = run("stop", "we")
checks["an ambiguous partial refuses instead of guessing"] = (
    o.fatal is not None and o.fatal.key == "resolve_multiple"
    and ck.stopped == [])

# ── the three refusals, in order ─────────────────────────────────────
o, _, ck = run("stop", "docksentry")
checks["refusal 1: it will not stop itself"] = (
    o.replies[0].key == "lifecycle_refused_self" and not o.replies[0].ok)
checks["…and did not stop anything"] = ck.stopped == []

o, _, ck = run("restart", "docksentry")
checks["refusal 1 covers restart too"] = (
    o.replies[0].key == "lifecycle_refused_self")

o, _, _ = run("start", "docksentry")
checks["…but not start — that cannot kill PID 1"] = (
    o.replies[0].key == "lifecycle_started")

o, _, ck = run("stop", "plex", busy=lambda host: True)
checks["refusal 2: nothing runs while an update does"] = (
    o.replies[0].key == "lifecycle_busy" and ck.stopped == [])
checks["…and it is the wording that explains what to do next"] = (
    o.replies[0].params.get("action") == "stop")

o, _, ck = run("stop", "plex", store=Store(protected=["plex"]))
checks["refusal 3: a protected container is not stopped"] = (
    o.replies[0].key == "lifecycle_refused_protected" and ck.stopped == [])

o, _, _ = run("restart", "plex", store=Store(protected=["plex"]))
checks["…but restart stays allowed on it"] = (
    o.replies[0].key == "lifecycle_restarted")

# Self before busy: being told "that's me, use /selfupdate" is the more
# useful answer than "try again later", because later will not help.
o, _, _ = run("stop", "docksentry", busy=lambda host: True)
checks["the self refusal is checked before the busy one"] = (
    o.replies[0].key == "lifecycle_refused_self")

# ── the protect label beats the toggle, and a flaky inspect does not ──
ck = Checker(labels={"plex": {"protect": True}})
checks["a docksentry.protect label protects on its own"] = (
    lifecycle.is_protected("plex", ck, Store()) is True)
ck = Checker(labels={"plex": {"protect": False}})
checks["…and an explicit false label lifts the toggle"] = (
    lifecycle.is_protected("plex", ck, Store(protected=["plex"])) is False)
checks["a failing inspect falls back to the toggle, not to unprotected"] = (
    lifecycle.is_protected("plex", Checker(boom=True),
                           Store(protected=["plex"])) is True)

# ── failures are reported, not swallowed ─────────────────────────────
o, _, _ = run("stop", "plex", checker=Checker(stop_ok=False))
checks["a failed stop says so"] = (
    o.replies[0].key == "lifecycle_stop_failed" and not o.replies[0].ok)
checks["…and carries the reason"] = "daemon said no" in o.replies[0].params["error"]
checks["…and is not counted as a change"] = not o.changed

o, _, _ = run("start", "plex", backend=Backend(rc=1, stderr="no such image"))
checks["a failed start carries the daemon's own words"] = (
    o.replies[0].key == "lifecycle_start_failed"
    and "no such image" in o.replies[0].params["error"])

o, _, _ = run("stop", "nosuch")
checks["an unknown container is fatal, not a per-host error"] = (
    o.fatal is not None and o.fatal.key == "resolve_not_found")

o, _, _ = run("stop", "")
checks["no argument gets the usage line"] = (
    o.fatal is not None and o.fatal.key == "lifecycle_usage")

# ── globs ────────────────────────────────────────────────────────────
o, _, ck = run("stop", "web*")
keys = [r.key for r in o.replies]
checks["a glob leads with a header"] = keys[0] == "glob_action_header"
checks["…that counts the matches"] = o.replies[0].params["count"] == 2
checks["…and acts on each one"] = sorted(ck.stopped) == ["web", "web-db"]
checks["…rendered as one message, not one per container"] = o.grouped

# Our own rollback leftovers are not containers anyone means.
be = Backend(names=["web"])
checks["`_old` leftovers never match a glob"] = (
    lifecycle.match_glob("web*", backend=be) == ["web"])

# The guards are not skipped for being part of a batch — this is the one
# that would hurt: `/stop *` must not take Docksentry down with it.
o, _, ck = run("stop", "*")
checks["a glob does not exempt the self guard"] = (
    "docksentry" not in ck.stopped
    and "lifecycle_refused_self" in [r.key for r in o.replies])

o, _, ck = run("stop", "*", store=Store(protected=["plex"]))
checks["…nor the protect guard"] = (
    "plex" not in ck.stopped
    and "lifecycle_refused_protected" in [r.key for r in o.replies])

o, _, _ = run("stop", "nothing*")
checks["a glob matching nothing says so once"] = (
    o.fatal is not None and o.fatal.key == "glob_no_match")

checks["a plain name is not treated as a pattern"] = (
    not lifecycle.is_glob("web") and lifecycle.is_glob("web*")
    and lifecycle.is_glob("web?") and lifecycle.is_glob("web[12]"))

# ── multi-host ───────────────────────────────────────────────────────
class Host:
    def __init__(self, name, local=False):
        self.name = name
        self.is_local = local

backends = {"a": Backend(names=["web"]), "b": Backend(names=["plex"])}
checkers = {"a": Checker(), "b": Checker()}
hosts = [Host("a", local=True), Host("b")]
o = lifecycle.act("stop", hosts,
                  backend_for=lambda h: backends[h.name],
                  checker_for=lambda h: checkers[h.name],
                  store_for=lambda h: Store(), partial="plex")
checks["a container living on one host is found there"] = (
    len(o.replies) == 1 and o.replies[0].host.name == "b")
checks["…and the host that does not have it stays quiet"] = (
    checkers["a"].stopped == [] and checkers["b"].stopped == ["plex"])

o = lifecycle.act("stop", hosts,
                  backend_for=lambda h: backends[h.name],
                  checker_for=lambda h: checkers[h.name],
                  store_for=lambda h: Store(), partial="nowhere")
checks["a container on no host is one error, not one per host"] = (
    o.fatal is not None and not o.replies)

# ── an update on one host ────────────────────────────────────────────
# `busy(host)` is asked for the host of each target. Host a updates:
# nothing is stopped, started or restarted there, and host b goes on.
class Asked:
    """`busy`, answering for the hosts in `held` and writing down who it
    was asked about."""
    def __init__(self, *held):
        self.held, self.about = set(held), []

    def __call__(self, host):
        self.about.append(getattr(host, "name", host))
        return getattr(host, "name", host) in self.held


def world(names_a=("web",), names_b=("web",)):
    bes = {"a": Backend(names=list(names_a)), "b": Backend(names=list(names_b))}
    cks = {"a": Checker(), "b": Checker()}
    core = dict(backend_for=lambda h: bes[h.name],
                checker_for=lambda h: cks[h.name],
                store_for=lambda h: Store())
    return bes, cks, core


for verb, done in (("stop", "lifecycle_stopped"),
                   ("start", "lifecycle_started"),
                   ("restart", "lifecycle_restarted")):
    bes, cks, core = world()
    asked = Asked("a")
    o = lifecycle.act(verb, hosts, partial="web", busy=asked, **core)
    by_host = {r.host.name: r for r in o.replies}

    def reached(h):
        if verb == "stop":
            return cks[h].stopped == ["web"]
        return any(c[:1] == [verb] for c in bes[h].calls)
    checks[f"per host: a {verb} is refused on the host that updates"] = (
        by_host["a"].key == "lifecycle_busy" and not by_host["a"].ok
        and by_host["a"].params.get("action") == verb and not reached("a"))
    checks[f"…and the {verb} runs on the host that does not"] = (
        by_host["b"].key == done and by_host["b"].ok and reached("b")
        and o.changed)
    checks[f"…and `busy` was asked about each {verb}'s own host"] = (
        asked.about == ["a", "b"])

# The other way round, so it is the host that decides and not the order.
bes, cks, core = world()
o = lifecycle.act("stop", hosts, partial="web", busy=Asked("b"), **core)
checks["per host: with the other host updating it is the other way round"] = (
    [(r.host.name, r.key) for r in o.replies]
    == [("a", "lifecycle_stopped"), ("b", "lifecycle_busy")]
    and cks["a"].stopped == ["web"] and cks["b"].stopped == [])

# Everything held (the scheduled pass, a self-update): every host refuses.
bes, cks, core = world()
o = lifecycle.act("stop", hosts, partial="web", busy=Asked("a", "b"), **core)
checks["per host: with every host held every host refuses"] = (
    [r.key for r in o.replies] == ["lifecycle_busy"] * 2
    and cks["a"].stopped == [] and cks["b"].stopped == [] and not o.changed)

# Nobody to ask (no engine): nothing is refused for an update.
bes, cks, core = world()
o = lifecycle.act("stop", hosts, partial="web", **core)
checks["per host: without a `busy` nothing is refused for an update"] = (
    [r.key for r in o.replies] == ["lifecycle_stopped"] * 2)

# The plan, which decides whether a stop is worth asking about.
bes, cks, core = world()
asked = Asked("a")
o, work = lifecycle.plan("stop", hosts, partial="web", busy=asked, **core)
checks["per host: the plan refuses the host that updates up front…"] = (
    [(r.host.name, r.key) for r in o.replies] == [("a", "lifecycle_busy")])
checks["…and asks about the other one only"] = (
    [(h.name, ns) for h, ns in work] == [("b", ["web"])]
    and asked.about == ["a", "b"])
checks["…and stops nothing by planning"] = (
    cks["a"].stopped == [] and cks["b"].stopped == [])
o, work = lifecycle.plan("stop", hosts, partial="web", busy=Asked("a", "b"),
                         **core)
checks["per host: a plan with every host held has nothing to ask"] = (
    work == [] and [r.key for r in o.replies] == ["lifecycle_busy"] * 2)

# A glob: every match on the host that updates is refused, each match on
# the other host is run.
bes, cks, core = world(names_a=("web", "web-db"), names_b=("web", "webdav"))
o = lifecycle.act("stop", hosts, partial="web*", busy=Asked("a"), **core)
checks["per host: a glob stops nothing on the host that updates"] = (
    cks["a"].stopped == []
    and [r.key for r in o.replies].count("lifecycle_busy") == 2)
checks["…and every match on the other host"] = (
    sorted(cks["b"].stopped) == ["web", "webdav"])
bes, cks, core = world(names_a=("web", "web-db"), names_b=("web", "webdav"))
o, work = lifecycle.plan("stop", hosts, partial="web*", busy=Asked("a"),
                         **core)
checks["per host: a glob's plan asks about the other host's matches only"] = (
    [(h.name, sorted(ns)) for h, ns in work] == [("b", ["web", "webdav"])]
    and [r.host.name for r in o.replies] == ["a", "a"])

# One command looks once per host. An update that starts while a glob is
# being worked through must not split the answer: the host was free at the
# first look, so the whole command runs; and the other way round.
class Flips:
    """`busy` that answers `first` once and the opposite afterwards."""
    def __init__(self, first):
        self.first, self.n = first, 0

    def __call__(self, host):
        self.n += 1
        return self.first if self.n == 1 else not self.first


for first in (False, True):
    for how in ("act", "plan"):
        bes, cks, core = world(names_a=("web-1", "web-2", "web-3"), names_b=())
        flip = Flips(first)
        if how == "act":
            o = lifecycle.act("restart", hosts[:1], partial="web-*",
                              busy=flip, **core)
            keys = [r.key for r in o.replies if r.key != "glob_action_header"]
            same = len(set(keys)) == 1
        else:
            o, work = lifecycle.plan("restart", hosts[:1], partial="web-*",
                                     busy=flip, **core)
            same = (len(work) == 1 and len(work[0][1]) == 3) if not first \
                else (not work and len(o.replies) == 3)
        checks[f"one look per host: a glob's {how} gives one answer when "
               f"the host is {'busy' if first else 'free'} at the first "
               f"look and flips after"] = same
bes, cks, core = world(names_a=("web-1", "web-2"), names_b=("web-1",))
asked = Asked()
lifecycle.act("restart", hosts, partial="web-*", busy=asked, **core)
checks["one look per host: …and each host is asked once, not per container"] = (
    sorted(asked.about) == ["a", "b"])

# The order of the refusals holds per host too: "that is me" before
# "busy" before "protected".
bes, cks, core = world(names_a=("docksentry", "plex"), names_b=("plex",))
o = lifecycle.act("stop", hosts[:1], partial="docksentry", busy=Asked("a"),
                  **core)
checks["per host: the self refusal still comes before the busy one"] = (
    o.replies[0].key == "lifecycle_refused_self")
core["store_for"] = lambda h: Store(protected=["plex"])
o = lifecycle.act("stop", hosts, partial="plex", busy=Asked("a"), **core)
checks["per host: busy before protected on the host that updates, "
       "protected on the other"] = (
    [(r.host.name, r.key) for r in o.replies]
    == [("a", "lifecycle_busy"), ("b", "lifecycle_refused_protected")])

# ── and neither front end kept a copy ────────────────────────────────
tb = open(os.path.join(APP, "telegram_bot.py"), encoding="utf-8").read()
db = open(os.path.join(APP, "discord_bot.py"), encoding="utf-8").read()
checks["Telegram has no _lifecycle_action of its own"] = (
    "def _lifecycle_action" not in tb)
checks["Discord has no _lifecycle_action of its own"] = (
    "def _lifecycle_action" not in db)
checks["Telegram's lifecycle branch calls the core"] = (
    "lifecycle.act(" in tb)
checks["Discord's lifecycle path calls the core"] = ("lifecycle.act(" in db)
checks["the status button calls it too"] = tb.count("lifecycle.act(") >= 2
# Telegram still asks the question (to hide a Stop button that would be
# refused); Discord asks it through `lifecycle.plan`. Neither has a
# second implementation of the rule.
checks["neither reimplements the protect rule"] = (
    "lifecycle.is_protected(" in tb
    and "def _is_protected" not in db
    and "label_bool(" not in db)
checks["neither reimplements glob matching"] = (
    "fnmatch" not in tb and "fnmatch" not in db)

# The losing wording is gone from every language, not just from en.
import glob as _glob
import json
langs = sorted(_glob.glob(os.path.join(APP, "lang", "*.json")))
checks["all 16 languages are checked, not just en"] = len(langs) == 16
leftovers = [os.path.basename(f) for f in langs
             if "lifecycle_refused_busy" in json.load(open(f, encoding="utf-8"))]
checks["the duplicate busy wording is gone everywhere"] = leftovers == []
missing = [os.path.basename(f) for f in langs
           if "lifecycle_busy" not in json.load(open(f, encoding="utf-8"))]
checks["…and the surviving one exists everywhere"] = missing == []

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
