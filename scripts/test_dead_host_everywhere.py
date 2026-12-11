#!/usr/bin/env python3
"""A dead host is said and handled the same way everywhere (F1).

The 3.0 audit found a host that stops answering treated six different
ways, depending on where somebody met it (A03–A07, A12, A17, A20, A78,
A86, each reproduced on 0af5304 before this file was written):

  * Discord's /status and /check quoted the CLI's words — Python's argv
    for a timeout — where Telegram says one classified sentence (UX5);
  * that sentence points at `/hosts check <name>` when it cannot say
    why, and Discord's /hosts check took the name as an endpoint and
    answered "not an endpoint I speak";
  * a dead host in a Discord /updateall or a Web bulk update ended the
    whole request: the hosts after it were never updated, Discord said
    "Something went wrong" with the argv, the Web said nothing at all;
  * in Telegram's "Update all" it cost a timeout per entry in the netns
    snapshot (and three label reads per entry before that), and then a
    failure message that notifies per entry, each with the argv;
  * an update whose link broke after the rename, with a rollback that
    could not reach the host either, deleted the journal: the container
    stayed stopped as `<name>_old` with nothing to bring it back, and
    the message did not say so;
  * a host that did not answer when Docksentry started was reported as
    "could not be restored automatically, it needs a hand" although
    nothing had been tried and the next start tries again;
  * the scheduled pass skipped a host because some read had found it
    dead a moment ago, and reported it as down although it answered.

What is real here: the Telegram and Discord command fixtures of the
matrices (real bots, real engine, real registry, real link resolver;
only the CLI and the transports are stood in), the real batch,
`TelegramBot.run_updates` with a real `live_status.BatchStatus`, the
real `_update_standalone` with its real rollback and journal, the real
`recovery`, the real scheduler's `_check_host` and the real dead-host
memory. Every promise is checked in both directions.

Exits non-zero on any failure.
"""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import test_discord_dispatch_matrix as d                    # noqa: E402
import test_web_action_matrix as w                          # noqa: E402

m = d.m

import hosts as hostslib                                    # noqa: E402
import readouts                                             # noqa: E402
import recovery                                             # noqa: E402
import selfupdate                                           # noqa: E402

# The "stays up" watch of a finished swap (F12) without the real thirty
# seconds.
recovery.SLEEP = lambda s: None
from i18n import get_translator                             # noqa: E402

checks = {}
en = get_translator("en")


def check(label, ok, why=""):
    # One key, one check (F12): the /check row once reused the /status
    # row's key, and the second result overwrote the first, so the
    # /status one could never go red on its own.
    if label in checks:
        checks[f"{label} — a second check under the same key"] = False
    checks[label] = bool(ok)
    if not ok and why:
        print(f"      → {label}: {why}")


def dead(host, kind, seconds=None, t=en, key="host_dead"):
    """The UX5 sentence for `host`."""
    why = t(f"host_dead_{kind}", host=host)
    if seconds:
        return t(key + "_retry", host=host, why=why, seconds=seconds)
    return t(key, host=host, why=why)


def raw_free(text):
    return ("Command '[" not in text and "ssh: connect" not in text
            and "could not list containers" not in text)


m._TMP_ROOT = tempfile.mkdtemp(prefix="f1-dead-")
try:
    # ── 1. Discord /hosts check <managed host> (A04, A06, A07) ──────────
    # The sentence for a kind nobody named says "details: `/hosts check
    # nas`". On Discord that has to dial nas's endpoint, as Telegram's
    # does (`readouts.hostcheck_target`).
    hostslib.forget_unreachable()
    row = d.Row("multi")
    dialed = []
    row.bot._hostcheck_text = lambda ep: dialed.append(ep) or f"probe {ep}"
    managed = list(row.bot.hosts)
    nas_ep = readouts.hostcheck_target(managed, "nas")
    sink = io.StringIO()
    with contextlib.redirect_stdout(sink):
        for typed in ("nas", "NAS", "tcp://192.0.2.9:2375", "local"):
            try:
                row.bot._cmd_hosts({"check": typed})
            except Exception as e:                          # noqa: BLE001
                dialed.append(f"raised {type(e).__name__}")
    shutil.rmtree(row.data, ignore_errors=True)
    check("Discord /hosts check nas dials nas's endpoint, as Telegram does",
          "://" in nas_ep and dialed[:1] == [nas_ep], f"dialed {dialed!r}")
    check("…in any case", dialed[1:2] == [nas_ep], f"dialed {dialed!r}")
    check("…an endpoint goes as typed",
          dialed[2:3] == ["tcp://192.0.2.9:2375"], f"dialed {dialed!r}")
    check("…and the local host, which has no endpoint, as typed too",
          dialed[3:4] == ["local"], f"dialed {dialed!r}")

    # ── 2. Discord /status and /check say the UX5 sentence (A05) ─────────
    # The matrix's `multi`: `dead` times out, `refused` exits 1 with
    # ssh's "Connection refused" in the CLI's wrapper, `flaky` answers but its registry fails.
    # A read remembers a dead host, so its sentence has the next try (60 s
    # on the matrix's frozen clock) — Telegram's /status and /check say
    # exactly that (test_dead_host_line).
    rec, esc = d.run_scenario("multi", [d._c("status")])
    text = d.STEP_TEXT[0] if d.STEP_TEXT else ""
    lines = text.split("\n")
    check("Discord /status: a host that timed out is the UX5 sentence",
          not esc and dead("dead", "timeout", 60) in lines,
          f"text {text!r}")
    check("…a refused one says it was refused",
          dead("refused", "refused", 60) in lines, f"text {text!r}")
    check("…the CLI's words are not in the answer", raw_free(text),
          f"text {text!r}")
    check("…the hosts that answered are listed as before",
          any(ln.endswith("@nas") or "@nas" in ln for ln in lines
              if ln.startswith(("🟢", "🔴", "🟡", "⚪", "⏹"))),
          f"text {text!r}")

    rec, esc = d.run_scenario("multi", [d._c("check")])
    text = d.STEP_TEXT[0] if d.STEP_TEXT else ""
    lines = text.split("\n")
    check("Discord /check: a host that timed out is the UX5 sentence",
          not esc and dead("dead", "timeout", 60) in lines,
          f"text {text!r}")
    check("…a refused one says it was refused (/check)",
          dead("refused", "refused", 60) in lines, f"text {text!r}")
    check("…a host whose daemon answered keeps its own words",
          any(ln.startswith("⚠️ Host `flaky` could not be checked:")
              for ln in lines), f"text {text!r}")
    check("…and no argv or ssh line in the answer", raw_free(text),
          f"text {text!r}")

    # Asked again while the memory holds them: the same sentence, the
    # seconds from the memory (Telegram's `_dead_line`).
    rec, esc = d.run_scenario("multi", [d._c("check"), d._c("status")])
    text = d.STEP_TEXT[1] if len(d.STEP_TEXT) > 1 else ""
    check("Discord /status after /check: the remembered hosts say the "
          "same sentence, not the remembered words",
          not esc and dead("dead", "timeout", 60) in text.split("\n")
          and raw_free(text), f"text {text!r}")

    # A host whose daemon answered and something else failed keeps its
    # own words in /check, cut to 80 characters as before.
    import discord_bot                                      # noqa: E402
    _long = "manifest unknown: " + "x" * 200
    _said = discord_bot.DiscordBot._check_error(None, RuntimeError(_long))
    check("…its words cut to 80 characters", _said == _long[:80],
          f"said {_said!r}")

    # ── 3. Discord /updateall over a dead host (A03) ─────────────────────
    # local and nas have `web` pending; two more on `dead`, which times out
    # on every call, and one on `flaky`, the host after it.
    steps = [("add_pending", "app", "img:1", "dead"),
             ("add_pending", "app2", "img:2", "dead"),
             ("add_pending", "cache", "redis:7", "flaky"),
             d._c("updateall", ("host", "all")), ("press", "updateall")]
    rec, esc = d.run_scenario("multi", steps)
    press = rec["steps"][-1] if rec["steps"] else {}
    out = press.get("out", [])
    final = d.STEP_TEXT[-1] if d.STEP_TEXT else ""
    events = press.get("events", [])
    check("Discord /updateall: a dead host ends nothing — the others are "
          "updated", not esc and "update_container@local:web" in events
          and "update_container@nas:web" in events
          and "update_container@flaky:cache" in events, f"events {events!r}")
    check("…no 'Something went wrong', no handler error",
          not any("Something went wrong" in o or "component error" in o
                  for o in out), f"out {out!r}")
    _names = "`app`, `app2`"
    _line = en("update_host_dead", line=dead("dead", "timeout"),
               names=_names)
    check("…one line for the dead host, naming what was not tried",
          final.split("\n").count(_line) == 1
          and final.count("`app`") == 1, f"final {final!r}")
    check("…the successes are in the same answer",
          final.count("✅") == 3, f"final {final!r}")
    check("…the argv is not", raw_free(final), f"final {final!r}")
    check("…and the dead host is asked once — one netns read, no label "
          "read per entry", press.get("hosts", {}).get("dead")
          == "inspect --format", f"hosts {press.get('hosts')!r}")
    cards = [o for o in out if "Update FAILED" in o]
    check("…one failure card for the dead host on the other channels, "
          "not one per entry", len(cards) == 1 and "dead" in cards[0],
          f"cards {cards!r}")

    # The other direction: without a dead host the answer has no such line.
    rec, esc = d.run_scenario("multi", [d._c("updateall", ("host", "all")),
                                        ("press", "updateall")])
    final = d.STEP_TEXT[-1] if d.STEP_TEXT else ""
    check("…and without a dead host, no such line",
          not esc and "not tried" not in final and final.count("✅") == 2,
          f"final {final!r}")

    # Discord /update <name> over every host: the same, one job per host.
    rec, esc = d.run_scenario("multi", [
        ("add_pending", "web", "nginx:1.25", "dead"),
        d._c("update", ("container", "web"), ("host", "all"))])
    step = rec["steps"][-1] if rec["steps"] else {}
    final = d.STEP_TEXT[-1] if d.STEP_TEXT else ""
    check("Discord /update web host:all: a dead host is one line, the "
          "others are updated",
          not esc and "update_container@local:web" in step.get("events", [])
          and "update_container@nas:web" in step.get("events", [])
          and en("update_host_dead", line=dead("dead", "timeout"),
                 names="`web`") in final.split("\n")
          and "Something went wrong" not in final,
          f"final {final!r}, events {step.get('events')!r}")

    # ── 4. Web bulk update over a dead host (A03) ────────────────────────
    P = w.P
    rec, esc = w.run_scenario("multi", [
        ("add_pending", "app", "img:1", "dead"),
        ("add_pending", "app2", "img:2", "dead"),
        P("/api/bulk", ("action", "update"),
          ("names", "dead/app,dead/app2,web,nas/web"))])
    step = rec["steps"][-1] if rec["steps"] else {}
    out = step.get("out", [])
    told = "\n".join(o for o in out if "telegram" in o or "Update" in o)
    # Asserted on the updates that ran, not on pending: since F1 the
    # worker drops every target from pending whether it ran or not, so a
    # pending check passed with local and nas never tried (review of
    # 8d996d6, measured with a `break` after the dead host's batch).
    check("Web bulk update: a dead host first in the list ends nothing — "
          "local and nas are updated",
          not esc and not any("Web UI update error" in o for o in out)
          and "update_container@local:web" in step.get("events", [])
          and "update_container@nas:web" in step.get("events", []),
          f"out {out!r}, events {step.get('events')!r}")
    check("…the result reaches Telegram with one line for the dead host",
          any(en("update_host_dead", line=dead("dead", "timeout"),
                 names=_names) in o for o in out), f"out {out!r}")
    check("…the dead host is asked once",
          step.get("hosts", {}).get("dead") == "inspect --format",
          f"hosts {step.get('hosts')!r}")
    check("…and no argv in what anyone is told", raw_free(told),
          f"told {told!r}")
finally:
    shutil.rmtree(m._TMP_ROOT, ignore_errors=True)
    hostslib.forget_unreachable()


# ── 5. Telegram "Update all" with a dead host (A20) ─────────────────────
from telegram_bot import TelegramBot                        # noqa: E402
from update_engine import UpdateEngine                      # noqa: E402


class Ck:
    """One host's checker: `dead` times out on every read."""

    def __init__(self, label, dead=False):
        self.label, self.dead = label, dead
        self.netns_asked, self.updated = [], []
        self.backend = types.SimpleNamespace(name=label)

    def netns_target_name(self, name):
        self.netns_asked.append(name)
        if self.dead:
            raise subprocess.TimeoutExpired(
                ["docker", "-H", f"ssh://{self.label}", "inspect", name], 30)
        return None

    def update_container(self, name, image, **kw):
        self.updated.append(name)
        return True, "OK"

    def image_version_label(self, image):
        return ""


class Host:
    def __init__(self, name, checker, local=False):
        self.name, self.checker, self.is_local = name, checker, local
        self.endpoint = "" if local else f"ssh://{name}"
        self.store = types.SimpleNamespace(
            get_groups=lambda: {}, get_cooldown=lambda n: 0,
            get_ask_before_major=lambda: [],
            add_pending_major=lambda *a, **k: None)


class Registry(list):
    is_multi = True

    def get(self, name):
        return next((h for h in self if h.name == name), None)


class OneHost(Registry):
    """A single-host install: the local host and nothing else."""
    is_multi = False


def update_all(entries, lc, nc, one=False, links=None, urls=None):
    """`TelegramBot.run_updates(local checker, entries)` as "Update all"
    calls it, with a status that is live (the sends answer a message id).
    `one`: a single-host install (only `lc`). Returns (sends, edits,
    enriched, removed, cards)."""
    reg = (OneHost([Host("local", lc, local=True)]) if one else
           Registry([Host("local", lc, local=True), Host("nas", nc)]))
    e = UpdateEngine.__new__(UpdateEngine)
    e._update_lock = threading.Lock()
    e._update_queue, e._update_queue_lock = [], threading.Lock()
    e._queued_selfupdate, e._updating, e._swap_in_flight = None, {}, False
    e.hosts = reg
    e.config = types.SimpleNamespace(pending_file="/nonexistent",
                                     auto_update_all=False)
    e.store = reg[0].store
    e.store.get_pinned = lambda: []
    e.store.get_autoupdate = lambda: []
    e._is_major_bump = lambda u, c: (False, "", "")
    e._display_name = lambda u: f"`{u['name']}`"
    e._t = en
    e._sleep = lambda s: None
    enriched, cards = [], []
    e._enrich_with_source_url = lambda ups: enriched.extend(
        (u.get("host"), u["name"]) for u in ups)
    if links is not None:
        e.link_resolver = links

    def card(name, *a, **k):
        cards.append(name)
        if urls is not None:
            urls.append(k.get("source_url"))
    e.notifier = types.SimpleNamespace(send_update_result=card)
    sends, edits, removed = [], [], []

    def send(text, *a, **k):
        sends.append((text, k))
        return {"ok": True, "result": {"message_id": len(sends)}}
    bot = types.SimpleNamespace(
        engine=e, hosts=reg, config=e.config, t=en,
        send_message=send,
        edit_message_text=lambda mid, text, *a, **k: edits.append(text)
        or True,
        _display_name=e._display_name,
        _process_update_batch=e._process_update_batch,
        _remove_from_pending=removed.extend,
        _run_queued_selfupdate=lambda: None)
    sink = io.StringIO()
    with contextlib.redirect_stdout(sink):
        try:
            TelegramBot.run_updates(bot, lc,
                                    updates=[dict(u) for u in entries])
        except Exception as ex:                             # noqa: BLE001
            sends.append((f"raised {type(ex).__name__}: {ex}", {}))
    return sends, edits, enriched, removed, cards


NAS20 = [{"name": f"svc{i}", "image": f"img{i}:1", "host": "nas"}
         for i in range(20)]
lc, nc = Ck("local"), Ck("nas", dead=True)
sends, edits, enriched, removed, cards = update_all(NAS20, lc, nc)
# The opening goes out once too since F6 (A40). The host's one line is
# the batch's last step, so it is not a message of its own: the closing
# message carries it (06.12.2026), the alerts are the one-try sends
# between the two.
alerts = [t for t, k in sends[1:] if k.get("once")]
everything = "\n".join([t for t, _k in sends] + edits)
check("Telegram Update all, 20 entries on a dead host: one netns read, "
      "not 20", nc.netns_asked == ["svc0"], f"asked {nc.netns_asked!r}")
check("…the dead host's entries are not handed to the link resolver",
      [n for h, n in enriched if h == "nas"] == [], f"enriched {enriched!r}")
check("…two messages that notify: the opening and the result, which "
      "carries the host's line",
      len(sends) == 2 and len(alerts) == 0,
      f"{len(sends)} sends, {len(alerts)} alerts: "
      f"{[t[:60] for t, _k in sends]!r}")
_all = ", ".join(f"`svc{i}`" for i in range(20))
_nas_line = en("update_host_dead", line=dead("nas", "timeout"), names=_all)
check("…the result carries the host's one line, naming all 20",
      sends[-1][0].endswith("\n" + _nas_line), f"last {sends[-1][0]!r}")
check("…the closing count says 20 failed",
      en("sum_failed", n=20) in sends[-1][0] if sends else False,
      f"last {sends[-1][0] if sends else None!r}")
check("…no argv anywhere", raw_free(everything), f"{everything[:300]!r}")
check("…one card for the other channels, not 20",
      cards == ["nas"], f"cards {cards!r}")
check("…nothing recreated there", nc.updated == [], f"{nc.updated!r}")

# One entry on a dead host keeps its own card, and with it the link that
# needs nothing from the host: a manual one, else the registry's page.
# Since F1 the dead host's entries skip the link resolver, and the card
# went out without one (review of 8d996d6).
from link_resolver import LinkResolver                      # noqa: E402
from container_store import host_key                        # noqa: E402
_manual = {host_key("nas", "web"): "https://example.org/web/changes"}
_links = LinkResolver(types.SimpleNamespace(get_link=_manual.get), None)
_urls = []
lc, nc = Ck("local"), Ck("nas", dead=True)
update_all([{"name": "web", "image": "nginx:1.25", "host": "nas"}], lc, nc,
           links=_links, urls=_urls)
check("one entry on a dead host: its card keeps the manual link",
      _urls == ["https://example.org/web/changes"], f"urls {_urls!r}")
_urls = []
lc, nc = Ck("local"), Ck("nas", dead=True)
update_all([{"name": "app", "image": "lscr.io/linuxserver/sonarr:4",
             "host": "nas"}], lc, nc, links=_links, urls=_urls)
_guess = LinkResolver.guess_registry_overview_url(
    "lscr.io/linuxserver/sonarr:4")
check("…and without one, the registry's page",
      bool(_guess) and _urls == [_guess] and nc.netns_asked == ["app"],
      f"urls {_urls!r}, guess {_guess!r}, asked {nc.netns_asked!r}")

# A single-host install whose own daemon hangs: the same, one alert.
LOCAL3 = [{"name": f"app{i}", "image": f"img{i}:1"} for i in range(3)]
lc = Ck("local", dead=True)
sends, edits, enriched, removed, cards = update_all(LOCAL3, lc, None,
                                                    one=True)
# The opening goes out once too since F6 (A40); the alerts are the
# one-try sends after it.
alerts = [t for t, k in sends[1:] if k.get("once")]
check("a single-host install whose daemon hangs: asked once, the result "
      "carries one line naming the three",
      lc.netns_asked == ["app0"] and len(alerts) == 0
      and "`app0`, `app1`, `app2`" in sends[-1][0] and len(sends) == 2,
      f"asked {lc.netns_asked!r}, sends {[t[:60] for t, _k in sends]!r}")

MIXED = ([{"name": "web", "image": "nginx:1", "host": "local"}]
         + NAS20[:3] + [{"name": "db", "image": "pg:16", "host": "local"}])
lc, nc = Ck("local"), Ck("nas", dead=True)
sends, edits, enriched, removed, cards = update_all(MIXED, lc, nc)
check("Telegram Update all over local and a dead nas: local is updated",
      lc.updated == ["web", "db"], f"local {lc.updated!r}")
check("…and its entries are enriched as before",
      ("local", "web") in enriched and ("local", "db") in enriched,
      f"enriched {enriched!r}")
check("…nas costs one read",
      nc.netns_asked == ["svc0"], f"asked {nc.netns_asked!r}")
check("…and the snapshot leaves pending as every Update all does",
      sorted(removed) == sorted([("local", "web"), ("local", "db")]
                                + [("nas", f"svc{i}") for i in range(3)]),
      f"removed {removed!r}")

# The other direction: a host that answers is read per entry, as before.
lc, nc = Ck("local"), Ck("nas")
sends, edits, enriched, removed, cards = update_all(NAS20[:3], lc, nc)
check("…and a host that answers has every entry read and updated",
      nc.netns_asked == ["svc0", "svc1", "svc2"]
      and nc.updated == ["svc0", "svc1", "svc2"]
      and not [t for t, k in sends[1:] if k.get("once")],
      f"asked {nc.netns_asked!r}, updated {nc.updated!r}")


# A failure that is not the host's (an inspect the daemon refused for
# one container) does not stop the others on that host being read.
class OneBad(Ck):
    def netns_target_name(self, name):
        self.netns_asked.append(name)
        if name == "svc0":
            raise RuntimeError("Error: No such object: svc0")
        return None


lc, nc = Ck("local"), OneBad("nas")
sends, edits, enriched, removed, cards = update_all(NAS20[:3], lc, nc)
check("…and one container's own failure does not take its host down",
      nc.netns_asked == ["svc0", "svc1", "svc2"]
      and nc.updated == ["svc1", "svc2"], f"asked {nc.netns_asked!r}, "
      f"updated {nc.updated!r}")


# ── 6. The link breaks after the rename (A17) ───────────────────────────
import update_checker                                       # noqa: E402
from update_checker import UpdateChecker                    # noqa: E402

R = lambda rc=0, out="", err="": types.SimpleNamespace(     # noqa: E731
    returncode=rc, stdout=out, stderr=err)


class Link:
    """nas over SSH: answers until `web` is renamed, then (`cut`) every
    call times out."""
    name = "nas"

    def __init__(self, cut=True, fail_run=None, refuse_back=False):
        self.cut, self.fail_run = cut, fail_run
        self.refuse_back = refuse_back
        self.down = False
        self.names = {"web"}
        # `{{.State.Status}}` by name; running where not said (F9).
        self.status = {}

    def _gone(self, what):
        if self.down:
            raise subprocess.TimeoutExpired(
                ["docker", "-H", "ssh://nas", what], 30)

    def rename(self, src, dst, timeout=None):
        self._gone("rename")
        if self.refuse_back and src.endswith("_old"):
            return R(1, "", "Error: name already in use")
        self.names.discard(src)
        self.names.add(dst)
        if self.cut:
            self.down = True
        return R()

    def ps(self, **k):
        self._gone("ps")
        return R(0, "\n".join(sorted(self.names)) + "\n")

    def run(self, args, timeout=None):
        self._gone(args[0] if args else "?")
        if args[:1] == ["run"] and self.fail_run is not None:
            raise self.fail_run
        if args[:1] == ["inspect"] and "--format" in args:
            # "Not there" in the daemon's words: a bare exit 1 reads as
            # no answer since F7 (`_probe_id`).
            if args[-1] not in self.names:
                return R(1, "", f"Error: No such object: {args[-1]}")
            if "{{.State.Status}}" in args:
                return R(0, self.status.get(args[-1], "running") + "\n")
            if getattr(selfupdate, "STAY_FORMAT", None) in args:
                return R(0, self.status.get(args[-1], "running")
                         + " 0 2026-12-03T00:00:00Z none\n")
            return R(0, "id")
        if args[:1] == ["inspect"]:
            return R(0, json.dumps([{
                "Name": "/web", "Config": {"Image": "nginx:1.25", "Env": [],
                                           "Labels": {}},
                "HostConfig": {"RestartPolicy": {"Name": "no"},
                               "Binds": [], "PortBindings": {}},
                "Mounts": []}]))
        return R()

    def __getattr__(self, verb):
        if verb.startswith("_"):
            raise AttributeError(verb)

        def call(*a, **k):
            self._gone(verb)
            if verb == "rm" and a:
                self.names.discard(a[0])
            if verb == "start" and a:
                return R(0 if a[0] in self.names else 1)
            return R()
        return call


def notes(data):
    """Every journal note under `data`, by the container it names —
    wherever it is kept."""
    out = {}
    for f in sorted(os.listdir(data)):
        p = os.path.join(data, f)
        if f.startswith("update_inflight") and os.path.isfile(p):
            try:
                with open(p, encoding="utf-8") as fh:
                    out[json.load(fh).get("name")] = f
            except ValueError:
                pass
    return out


def standalone(link, data, name="web"):
    c = UpdateChecker.__new__(UpdateChecker)
    c.config = types.SimpleNamespace(
        docker_stop_timeout=10, container_cli="docker", debug=False,
        inflight_file=os.path.join(data, "update_inflight.json"))
    c._backend = link
    for n in ("_debug", "_trace", "_save_history"):
        setattr(c, n, lambda *a, **k: None)
    c._lifecycle_timeout = lambda: 30
    c._stop_container = lambda n, inspect_config=None: (True, "")
    c._get_image_defaults = lambda img: {}
    c._image_config = lambda img: {}
    c._cgroup_version = lambda backend: 2
    c._build_run_args = lambda *a, **k: ["docker", "run", "-d", name]
    c._before_ref = lambda n, i: i
    c._layer_farewell = lambda n: ""
    c._tail_logs = lambda n, lines=10: ""
    c._health_output = lambda n: ""
    c._verify_running_image = lambda n, i: (True, "")
    c._wait_healthy = lambda name, **kw: ("healthy", "running", "healthy")
    c._get_image_created = lambda img: ""
    c._get_image_size = lambda img: 0
    c._get_image_version_label = lambda img: ""
    c._format_version_arrow = lambda a, b: ""
    c._compose_files = lambda cf, wd: []
    c._audit_inspect_coverage = lambda config: None
    sleep = update_checker.time.sleep
    update_checker.time.sleep = lambda s: None
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            ok, msg = c._update_standalone(name, "nginx:1.26")
    except Exception as e:                                  # noqa: BLE001
        ok, msg = None, f"raised {type(e).__name__}: {e}"
    finally:
        update_checker.time.sleep = sleep
    return ok, str(msg), name in notes(data)


_data = tempfile.mkdtemp(prefix="f1-a17-")
try:
    ok, msg, kept = standalone(Link(), _data)
    check("the link breaks after the rename and the rollback cannot reach "
          "the host: the journal stays for the next start",
          ok is False and kept, f"ok {ok!r}, kept {kept}, msg {msg!r}")
    check("…and the message says web was renamed to web_old before the "
          "host went quiet",
          "the host stopped answering after `web` was renamed to `web_old`"
          in msg, f"msg {msg!r}")
    # The next start only acts on a note younger than a day
    # (`recovery.INFLIGHT_TRUST_SECONDS`); after that it says "not touched".
    # The message promised "the next start tries to bring it back" with no
    # such limit (review of ca5bf8e).
    check("…and says the next start helps only within a day, after that "
          "it is a hand's job",
          "within a day" in msg and "by hand" in msg
          and "if the host answers by then" in msg
          and "tries to bring it back" not in msg, f"msg {msg!r}")
    _data2 = tempfile.mkdtemp(prefix="f1-a17-", dir=_data)
    import recovery                                          # noqa: E402
    cfg = types.SimpleNamespace(
        inflight_file=os.path.join(_data, "update_inflight.json"))
    back = types.SimpleNamespace(
        ps=lambda **k: R(0, "web_old\n"),
        rename=lambda a, b, **k: R(),
        run=lambda *a, **k: R(), rm=lambda *a, **k: R())
    said = recovery.recover_interrupted_updates(
        cfg, [types.SimpleNamespace(name="nas", backend=back)], en)
    check("…which the next start then restores",
          said == en("recovery_restored", name="web @nas"), f"{said!r}")

    # The `docker run` that timed out may have reached the daemon before
    # the link dropped: Docker carries on after we stop waiting. Then both
    # `web` and `web_old` are there at the next start, and the new `web`
    # may never have started. The note's "the swap completed, remove the
    # backup" branch deleted `web_old` without a word (review of ca5bf8e,
    # measured): on 0af5304 the journal went and `web_old` stayed.
    class CreatedThenCut(Link):
        def run(self, args, timeout=None):
            self._gone(args[0] if args else "?")
            if args[:1] == ["run"]:
                self.names.add("web")
                self.down = True
                raise subprocess.TimeoutExpired(
                    ["docker", "-H", "ssh://nas", "run"], 120)
            return Link.run(self, args, timeout)

    _data5 = tempfile.mkdtemp(prefix="f1-a17-", dir=_data)
    link = CreatedThenCut(cut=False)
    ok, msg, kept = standalone(link, _data5)
    check("`docker run` reaches the daemon, then the link drops: the note "
          "is kept", ok is False and kept and
          sorted(link.names) == ["web", "web_old"],
          f"ok {ok!r}, kept {kept}, names {sorted(link.names)}, msg {msg!r}")
    link.down = False
    removed = []
    _rm = link.rm

    def _track_rm(n, **k):
        removed.append(n)
        return _rm(n, **k)
    link.rm = _track_rm
    cfg5 = types.SimpleNamespace(
        inflight_file=os.path.join(_data5, "update_inflight.json"))
    said = recovery.recover_interrupted_updates(
        cfg5, [types.SimpleNamespace(name="nas", backend=link)], en)
    check("…the next start finds both names and removes neither",
          removed == [] and sorted(link.names) == ["web", "web_old"],
          f"removed {removed}, names {sorted(link.names)}")
    check("…and says both are there, for a hand to pick",
          said == en("recovery_kept_both", name="web @nas", old="web_old"),
          f"said {said!r}")
    check("…once: the note is gone after saying it", notes(_data5) == {},
          f"notes {notes(_data5)}")
    # The host's own journal (a kill, not a broken link) keeps the old
    # way where `web` holds the name and runs: the swap finished, the
    # backup goes. Where `web` was only created — as here, by the run the
    # link cut — it is no proof, and the backup stays (pre-tag audit of
    # 3.0, P09: this check held the removal for any `web`).
    def _journal():
        with open(recovery.inflight_path(cfg5, "nas"), "w",
                  encoding="utf-8") as f:
            json.dump({"name": "web", "old_name": "web_old", "host": "nas",
                       "ts": __import__("time").time()}, f)
    _journal()
    link.status = {"web": "created"}
    said = recovery.recover_interrupted_updates(
        cfg5, [types.SimpleNamespace(name="nas", backend=link)], en)
    check("…the host's own journal with a `web` that was only created "
          "keeps the backup and says both are there",
          removed == [] and said == en("recovery_new_not_running",
                                       name="web @nas", old="web_old"),
          f"said {said!r}, removed {removed}")
    _journal()
    link.status = {}
    said = recovery.recover_interrupted_updates(
        cfg5, [types.SimpleNamespace(name="nas", backend=link)], en)
    check("…while the host's own journal still removes the backup when "
          "web holds the name and runs", said == "" and removed == ["web_old"],
          f"said {said!r}, removed {removed}")

    # The note has to live until that start. The next update of another
    # container on the same host — the next pass, a tap, "Update all" once
    # the link is back — used to write over the one journal file of the
    # host and then delete it (review of 8d996d6, measured): `web` stayed
    # `web_old` and nothing ever brought it back.
    _data4 = tempfile.mkdtemp(prefix="f1-a17-", dir=_data)
    link = Link()
    standalone(link, _data4)
    link.down = link.cut = False
    link.names.add("db")
    ok_db, msg_db, _k = standalone(link, _data4, "db")
    check("…a later update of another container on that host leaves "
          "web's note alone",
          ok_db is True and "web" in notes(_data4),
          f"db {ok_db!r} {msg_db!r}, notes {notes(_data4)}")
    link.names.add("cache")
    link.fail_run = subprocess.TimeoutExpired(["run"], 120)
    ok_c, msg_c, _k = standalone(link, _data4, "cache")
    check("…and so does one that fails and rolls back",
          ok_c is False and "web" in notes(_data4),
          f"cache {ok_c!r} {msg_c!r}, notes {notes(_data4)}")
    link.fail_run = None
    cfg4 = types.SimpleNamespace(
        inflight_file=os.path.join(_data4, "update_inflight.json"))
    # The local host first, with no `web` of its own: nas's note is not
    # its to act on (it would say "gone" and delete it).
    here = types.SimpleNamespace(ps=lambda **k: R(0, ""))
    said = recovery.recover_interrupted_updates(
        cfg4, [types.SimpleNamespace(name="local", backend=here),
               types.SimpleNamespace(name="nas", backend=link)], en)
    check("…and the next start, after those, brings web back",
          said == en("recovery_restored", name="web @nas")
          and "web" in link.names and "web_old" not in link.names,
          f"said {said!r}, names {sorted(link.names)}")
    check("…and the note is gone after that", notes(_data4) == {},
          f"notes {notes(_data4)}")

    # The other direction: the rollback reached the host — no journal left,
    # no such clause.
    ok, msg, kept = standalone(
        Link(cut=False, fail_run=subprocess.TimeoutExpired(["run"], 120)),
        _data2)
    check("…and when the rollback did reach the host, the journal goes and "
          "the message has no such clause",
          ok is False and not kept and "renamed to" not in msg
          and "within a day" not in msg,
          f"ok {ok!r}, kept {kept}, msg {msg!r}")
    # A host that answers and refuses the rename back. Until F7 the
    # journal went and the message was the error alone, with `web` left
    # stopped as `web_old` and nothing looking again. The note is kept
    # now (a kept note, not the host's journal: where both names are
    # there, the start leaves both), the message says where `web` is,
    # and the next start puts it back.
    _data3 = tempfile.mkdtemp(prefix="f1-a17-", dir=_data)
    _l3 = Link(cut=False, fail_run=RuntimeError("no such image"),
               refuse_back=True)
    ok, msg, kept = standalone(_l3, _data3)
    check("…and a host that answers but refuses the rename back: the note "
          "is kept, and the message says `web_old` is left stopped",
          ok is False and kept and "renamed to" not in msg
          and "`web_old` could not be put back as `web` and is left "
              "stopped" in msg and "within a day" in msg,
          f"ok {ok!r}, kept {kept}, msg {msg!r}")
    _l3.refuse_back = False
    _cfg3 = types.SimpleNamespace(
        inflight_file=os.path.join(_data3, "update_inflight.json"))
    with contextlib.redirect_stdout(io.StringIO()):
        said = recovery.recover_interrupted_updates(
            _cfg3, [types.SimpleNamespace(name="nas", backend=_l3)], en)
    check("…and the next start puts it back",
          said == en("recovery_restored", name="web @nas")
          and "web" in _l3.names and "web_old" not in _l3.names
          and notes(_data3) == {},
          f"said {said!r}, names {sorted(_l3.names)}, notes "
          f"{notes(_data3)}")
finally:
    shutil.rmtree(_data, ignore_errors=True)


# ── 6b. The kept note as a matrix (F1 Nachtrag) ─────────────────────────
# Wherever the link drops during a standalone update, what the update
# message promises the next start must hold there, with the host back
# and with it still dead. A note is only dropped without a word when
# `web` runs under its own name in the end. Before this, a rename that
# never reached the daemon left `web` stopped, the message promised that
# a restart looks again, and that restart dropped the note in silence
# (last review of a1c6a85, measured): `web` stayed down.
import recovery                                             # noqa: E402


class Daemon:
    """nas, where `web` runs (`ran`), and the link drops at one call:
    `cut` = (verb, how). `how` is "lost" (the call never reached the
    daemon), "reply" (the daemon did it, the answer was lost), "after"
    (it answered, the link drops right after) or, for `run` only,
    "created" (the daemon created `web` and the link dropped before it
    started it). Once dropped every call times out until `down` is
    cleared — the host back at the next start."""
    name = "nas"

    def __init__(self, cut, ran=True, refuse_start=False, stale=False):
        self.cut = cut
        self.state = {"web": "running" if ran else "exited"}
        if stale:
            # A `web_old` from some earlier run, not this one's backup.
            self.state["web_old"] = "exited"
        self.down = False
        self.refuse_start = refuse_start

    def _do(self, verb, act):
        if self.down:
            raise subprocess.TimeoutExpired(
                ["docker", "-H", "ssh://nas", verb], 30)
        how = self.cut[1] if self.cut and self.cut[0] == verb else None
        if how:
            self.cut = None
        if how == "lost":
            self.down = True
            raise subprocess.TimeoutExpired(
                ["docker", "-H", "ssh://nas", verb], 30)
        r = act(how)
        if how in ("reply", "created"):
            self.down = True
            raise subprocess.TimeoutExpired(
                ["docker", "-H", "ssh://nas", verb], 30)
        if how == "after":
            self.down = True
        return r

    def running(self):
        return sorted(n for n, s in self.state.items() if s == "running")

    def _set(self, n, s):
        if n not in self.state:
            return R(1, "", f"Error: No such container: {n}")
        self.state[n] = s
        return R()

    def stop(self, n, **k):
        return self._do("stop", lambda how: self._set(n, "exited"))

    def kill(self, n, **k):
        return self._do("kill", lambda how: self._set(n, "exited"))

    def _start(self, n):
        if self.refuse_start:
            return R(1, "", "Error: cannot start")
        return self._set(n, "running")

    def start(self, n, **k):
        return self._do("start", lambda how: self._start(n))

    def pull(self, *a, **k):
        return self._do("pull", lambda how: R())

    def ps(self, **k):
        return self._do("ps", lambda how: R(
            0, "\n".join(sorted(self.state)) + "\n"))

    def rm(self, n, **k):
        def act(how):
            self.state.pop(n, None)
            return R()
        return self._do("rm", act)

    def rename(self, src, dst, **k):
        def act(how):
            if src not in self.state or dst in self.state:
                return R(1, "", "Error: name in use or missing")
            self.state[dst] = self.state.pop(src)
            return R()
        return self._do("rename", act)

    def run(self, args, timeout=None):
        verb = args[0] if args else "?"

        def act(how):
            if verb == "run":
                self.state[args[-1]] = ("created" if how == "created"
                                        else "running")
                return R()
            if verb == "start":
                return self._start(args[-1])
            if verb == "inspect" and "--format" in args:
                n, fmt = args[-1], args[args.index("--format") + 1]
                if n not in self.state:
                    return R(1, "", f"Error: No such object: {n}")
                if fmt == "{{.State.Running}}":
                    return R(0, "true\n" if self.state[n] == "running"
                             else "false\n")
                if fmt == "{{.State.ExitCode}}":
                    return R(0, "0\n")
                return R(0, "id\n")
            if verb == "inspect":
                return R(0, json.dumps([{
                    "Name": "/web",
                    "State": {"Running": self.state.get("web") == "running"},
                    "Config": {"Image": "nginx:1.25", "Env": [],
                               "Labels": {}},
                    "HostConfig": {"RestartPolicy": {"Name": "no"},
                                   "Binds": [], "PortBindings": {}},
                    "Mounts": []}]))
            return R()
        return self._do(verb, act)


def update_on(d, data, tweak=None):
    """The real `_update_standalone` of `web` against daemon `d`, notes
    under `data`. Like `standalone`, but with the real `_stop_container`:
    the stop is one of the places the link can drop. `tweak(c)` changes
    the checker's stand-ins before the update runs."""
    c = UpdateChecker.__new__(UpdateChecker)
    c.config = types.SimpleNamespace(
        docker_stop_timeout=10, container_cli="docker", debug=False,
        inflight_file=os.path.join(data, "update_inflight.json"))
    c._backend = d
    for n in ("_debug", "_trace", "_save_history"):
        setattr(c, n, lambda *a, **k: None)
    c._lifecycle_timeout = lambda: 30
    c._get_image_defaults = lambda img: {}
    c._image_config = lambda img: {}
    c._cgroup_version = lambda backend: 2
    c._build_run_args = lambda *a, **k: ["docker", "run", "-d",
                                         "web"]
    c._before_ref = lambda n, i: i
    c._layer_farewell = lambda n: ""
    c._tail_logs = lambda n, lines=10: ""
    c._health_output = lambda n: ""
    c._verify_running_image = lambda n, i: (True, "")
    c._wait_healthy = lambda name, **kw: ("healthy", "running",
                                          "healthy")
    c._format_version_arrow = lambda a, b: ""
    c._audit_inspect_coverage = lambda config: None
    if tweak:
        tweak(c)
    sleep = update_checker.time.sleep
    update_checker.time.sleep = lambda s: None
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            return c._update_standalone("web", "nginx:1.26")
    except Exception as e:                          # noqa: BLE001
        return None, f"raised {type(e).__name__}: {e}"
    finally:
        update_checker.time.sleep = sleep


def start_on(d, data):
    """The next start of Docksentry, on daemon `d`, notes under `data`."""
    cfg = types.SimpleNamespace(
        inflight_file=os.path.join(data, "update_inflight.json"))
    with contextlib.redirect_stdout(io.StringIO()):
        return recovery.recover_interrupted_updates(
            cfg, [types.SimpleNamespace(name="nas", backend=d)], en)


def cell(cut, dead_at_start, ran=True, refuse_start=False, age=0,
         stale=False, daemon=None):
    """One cell: the update with the link dropping at `cut`, then the next
    start with the host back or still dead. Returns a dict of what was
    said and what runs. `stale`: an old `web_old` is there before the
    update; `daemon`: a `Daemon` subclass."""
    data = tempfile.mkdtemp(prefix="f1-cell-")
    try:
        d = (daemon or Daemon)(cut, ran=ran, refuse_start=refuse_start,
                               stale=stale)
        ok, msg = update_on(d, data)
        msg = str(msg)
        kept = "web" in notes(data)
        after_update = d.running()
        if age and kept:
            p = os.path.join(data, notes(data)["web"])
            with open(p, encoding="utf-8") as f:
                rec = json.load(f)
            rec["ts"] = rec.get("ts", 0) - age
            with open(p, "w", encoding="utf-8") as f:
                json.dump(rec, f)
        cfg = types.SimpleNamespace(
            inflight_file=os.path.join(data, "update_inflight.json"))
        hs = [types.SimpleNamespace(name="nas", backend=d)]
        d.cut = None
        d.down = dead_at_start
        with contextlib.redirect_stdout(io.StringIO()):
            said = recovery.recover_interrupted_updates(cfg, hs, en)
        out = {"ok": ok, "msg": msg, "kept": kept,
               "after_update": after_update, "said": said,
               "running": d.running(), "names": sorted(d.state),
               "left": "web" in notes(data)}
        if dead_at_start:
            # …and the start after that, with the host back.
            d.down = False
            with contextlib.redirect_stdout(io.StringIO()):
                out["then"] = recovery.recover_interrupted_updates(
                    cfg, hs, en)
            out["then_running"] = d.running()
            out["then_left"] = "web" in notes(data)
        return out
    finally:
        shutil.rmtree(data, ignore_errors=True)


# Only if the host answers by then: a start that finds it still deaf
# keeps the note, and after a day the note starts nothing (B17).
PROMISE = ("a restart of Docksentry within a day looks again if the host "
           "answers by then")
ABORTS = [
    # (label, cut, the message says, at the next start with the host
    #  back: said, running)
    ("before the stop", ("stop", "lost"),
     "may be stopped or still running", "", ["web"]),
    ("the stop received, its answer lost", ("stop", "reply"),
     "may be stopped or still running", "kept_started", ["web"]),
    ("after the stop", ("stop", "after"),
     "`web` is stopped", "kept_started", ["web"]),
    ("the rename not received", ("rename", "lost"),
     "`web` is stopped, as `web` or as `web_old`", "kept_started", ["web"]),
    ("the rename received, its answer lost", ("rename", "reply"),
     "`web` is stopped, as `web` or as `web_old`", "restored", ["web"]),
    ("the rename confirmed", ("rename", "after"),
     "renamed to `web_old`", "restored", ["web"]),
    ("the new container created, not started", ("run", "created"),
     "renamed to `web_old`", "kept_both", []),
    ("the new container started", ("run", "reply"),
     "renamed to `web_old`", "kept_both", ["web"]),
]
SAID = {
    "": "",
    "kept_started": en("recovery_kept_started", name="web @nas"),
    "restored": en("recovery_restored", name="web @nas"),
    "kept_both": en("recovery_kept_both", name="web @nas", old="web_old"),
}
DEAF = en("recovery_host_unreachable", name="web @nas", old="web_old")
_matrix = []
for label, cut, says, back_said, back_running in ABORTS:
    back = cell(cut, dead_at_start=False)
    dead_ = cell(cut, dead_at_start=True)
    _matrix.append((label, back, dead_))
    promised = PROMISE in back["msg"]
    check(f"matrix, {label}: the update message says what is known "
          f"({says!r}) and promises the restart's look",
          back["ok"] is False and says in back["msg"] and promised,
          f"msg {back['msg']!r}")
    check(f"matrix, {label}: the note is kept for that restart",
          back["kept"] and dead_["kept"],
          f"kept {back['kept']}/{dead_['kept']}")
    check(f"matrix, {label} × host back: the start says "
          f"{back_said or 'nothing'}, runs {back_running}, the note goes",
          back["said"] == SAID[back_said]
          and back["running"] == back_running and not back["left"],
          f"said {back['said']!r}, running {back['running']}, "
          f"names {back['names']}, note left {back['left']}")
    check(f"matrix, {label} × host back: dropped without a word only "
          f"when `web` runs under its name",
          back["said"] or "web" in back["running"],
          f"said {back['said']!r}, running {back['running']}")
    check(f"matrix, {label} × host still dead: the start says nothing was "
          "tried, nothing moves, the note stays",
          dead_["said"] == DEAF and dead_["left"]
          and dead_["running"] == dead_["after_update"],
          f"said {dead_['said']!r}, left {dead_['left']}, running "
          f"{dead_['running']} after update {dead_['after_update']}")
    check(f"matrix, {label} × host still dead: the start after that, with "
          "the host back, does what the start with the host back does",
          dead_["then"] == back["said"]
          and dead_["then_running"] == back["running"]
          and not dead_["then_left"],
          f"then {dead_['then']!r}, running {dead_['then_running']}, "
          f"left {dead_['then_left']}")
if os.environ.get("F1_MATRIX"):
    for label, back, dead_ in _matrix:
        print(f"{label}\n  update: {back['msg']!r}\n  kept {back['kept']}"
              f", running after update {back['after_update']}\n"
              f"  back: said {back['said']!r} running {back['running']} "
              f"note left {back['left']}\n  dead: said {dead_['said']!r} "
              f"left {dead_['left']} then {dead_['then']!r} "
              f"{dead_['then_running']}")

# The edges of the new branch: `web` stopped under its name.
_c = cell(("rename", "lost"), False, ran=False)
check("the rename not received, `web` stopped before the update: not "
      "started, and said, the note goes",
      _c["said"] == en("recovery_kept_stopped", name="web @nas")
      and _c["running"] == [] and not _c["left"],
      f"said {_c['said']!r}, running {_c['running']}, left {_c['left']}")
_c = cell(("rename", "lost"), False, refuse_start=True)
check("the rename not received, the start refused: said it needs a hand",
      _c["said"] == en("recovery_kept_stopped", name="web @nas")
      and _c["running"] == [] and not _c["left"],
      f"said {_c['said']!r}, running {_c['running']}, left {_c['left']}")
_c = cell(("rename", "lost"), False,
          age=recovery.INFLIGHT_TRUST_SECONDS + 60)
check("the rename not received, the note older than a day: not started, "
      "said it needs a hand (the message said so)",
      _c["said"] == en("recovery_kept_stopped", name="web @nas")
      and _c["running"] == [] and not _c["left"],
      f"said {_c['said']!r}, running {_c['running']}, left {_c['left']}")
# The host answers the listing and goes quiet at the next question: the
# note stays, as when the listing itself gets no answer.
_data = tempfile.mkdtemp(prefix="f1-cell-")
try:
    _cfg = types.SimpleNamespace(
        inflight_file=os.path.join(_data, "update_inflight.json"))
    with open(recovery.kept_path(_cfg, "nas", "web"), "w",
              encoding="utf-8") as f:
        json.dump({"name": "web", "old_name": "web_old", "host": "nas",
                   "ran": True, "ts": __import__("time").time()}, f)
    _d = Daemon(("inspect", "lost"))
    _d.state["web"] = "exited"
    with contextlib.redirect_stdout(io.StringIO()):
        said = recovery.recover_interrupted_updates(
            _cfg, [types.SimpleNamespace(name="nas", backend=_d)], en)
    check("a kept note, the host quiet after the listing: nothing was "
          "tried, the note stays", said == DEAF and "web" in notes(_data),
          f"said {said!r}, notes {notes(_data)}")
finally:
    shutil.rmtree(_data, ignore_errors=True)

# Review of af4aff3, each measured there with the reviewer's probes.
#
# (a) A note kept by a cut-off update, then a later update of `web` that
# went through: the note stayed, and a `web` the user stopped after that
# was started again at the next start, "the update was cut off".
for _label, _cut in (("before the stop", ("stop", "lost")),
                     ("the rename not received", ("rename", "lost"))):
    _data = tempfile.mkdtemp(prefix="f1-cell-")
    try:
        _d = Daemon(_cut)
        update_on(_d, _data)
        _kept = "web" in notes(_data)
        _d.down = False
        _d.cut = None
        _ok, _msg = update_on(_d, _data)
        _left = "web" in notes(_data)
        _d.state["web"] = "exited"          # the user stops it, on purpose
        _said = start_on(_d, _data)
        check(f"cut {_label}, then an update of `web` that went through: "
              "its note goes with it",
              _kept and _ok is True and not _left,
              f"kept {_kept}, ok {_ok} {str(_msg)[:80]!r}, left {_left}")
        check(f"…and a `web` the user stopped after that stays stopped, "
              f"nothing said at start ({_label})",
              _said == "" and _d.running() == [],
              f"said {_said!r}, running {_d.running()}")
    finally:
        shutil.rmtree(_data, ignore_errors=True)
# …but a later update that never got to read `web` (the host still dead)
# leaves the note where it was.
_data = tempfile.mkdtemp(prefix="f1-cell-")
try:
    _d = Daemon(("rename", "lost"))
    update_on(_d, _data)
    update_on(_d, _data)
    _left = "web" in notes(_data)
    _d.down = False
    _said = start_on(_d, _data)
    check("cut, then an update that never reached `web`: the note stays "
          "and the start brings `web` back",
          _left and _said == SAID["kept_started"]
          and _d.running() == ["web"],
          f"left {_left}, said {_said!r}, running {_d.running()}")
finally:
    shutil.rmtree(_data, ignore_errors=True)

# (b) An old `web_old` from some earlier run, and the link drops at or
# right after the stop: nothing of this run is under `web_old`. The start
# said "both are there, the new one may never have started" — there was
# no new one, and removing "the other" could remove the current `web`.
# `web` is looked at alone, as without the old one; `web_old` is not
# touched.
STALE = [
    # (label, cut, said at the next start, running)
    ("before the stop", ("stop", "lost"), "", ["web"]),
    ("the stop received, its answer lost", ("stop", "reply"),
     "kept_started", ["web"]),
    ("after the stop", ("stop", "after"), "kept_started", ["web"]),
    ("clearing it not received", ("rm", "lost"), "kept_started", ["web"]),
]
for _label, _cut, _said, _running in STALE:
    _c = cell(_cut, False, stale=True)
    check(f"an old `web_old`, cut {_label}: the start says "
          f"{_said or 'nothing'}, runs {_running}, the old one stays",
          _c["said"] == SAID[_said] and _c["running"] == _running
          and "web_old" in _c["names"] and not _c["left"],
          f"said {_c['said']!r}, running {_c['running']}, names "
          f"{_c['names']}, left {_c['left']}")


# (c) The link drops right after the stop and flaps: only `rm web` gets
# through. The rollback ran although nothing of this run was under
# `web_old`, took the unanswered `inspect web_old` for "there", and
# removed the user's only `web`; the start then said both were gone.
class Flap(Daemon):
    """Once the link is down, `rm web` still gets through."""

    def rm(self, n, **k):
        if self.down and n == "web":
            self.state.pop(n, None)
            return R()
        return super().rm(n, **k)


for _label, _cut, _stale in (("after the stop", ("stop", "after"), False),
                             ("clearing an old `web_old`", ("rm", "lost"),
                              True)):
    _c = cell(_cut, False, stale=_stale, daemon=Flap)
    check(f"a flapping link, cut {_label}: `web` is not removed, and the "
          "start brings it back",
          _c["said"] == SAID["kept_started"]
          and _c["running"] == ["web"],
          f"msg {_c['msg'][-80:]!r}, said {_c['said']!r}, names "
          f"{_c['names']}, running {_c['running']}")

# (d) A kept note, `web` stopped, and the start sent to it gets no answer:
# a start was tried, and may have reached the daemon. It used to say
# "nothing was tried yet". The note stays; the start after that finds
# `web` running (or not) and acts on that.
for _how in ("lost", "reply"):
    _data = tempfile.mkdtemp(prefix="f1-cell-")
    try:
        _cfg = types.SimpleNamespace(
            inflight_file=os.path.join(_data, "update_inflight.json"))
        with open(recovery.kept_path(_cfg, "nas", "web"), "w",
                  encoding="utf-8") as f:
            json.dump({"name": "web", "old_name": "web_old", "host": "nas",
                       "ran": True, "ts": __import__("time").time()}, f)
        _d = Daemon(("start", _how))
        _d.state["web"] = "exited"
        _said = start_on(_d, _data)
        _left = "web" in notes(_data)
        _d.down = False
        _then = start_on(_d, _data)
        _want = en("recovery_kept_start_unanswered", name="web @nas")
        check(f"a kept note, the start sent and its answer {_how}: said so, "
              "not 'nothing was tried', and the note stays",
              _said == _want and _said != DEAF and _left,
              f"said {_said!r}, left {_left}")
        check(f"…the start after that acts on what it finds ({_how})",
              _then == ("" if _how == "reply" else SAID["kept_started"])
              and _d.running() == ["web"] and "web" not in notes(_data),
              f"then {_then!r}, running {_d.running()}, "
              f"notes {notes(_data)}")
    finally:
        shutil.rmtree(_data, ignore_errors=True)


# (e) Review of 1dacd8a, each measured there with the reviewer's probes: a
# later update of `web` dropped the kept note as soon as it had read
# `web`. Where that update then failed, or was cut off itself, what the
# first message promised was lost: with both names there, a later stop the
# daemon refused left nothing for the start to say; a later cut at the
# stop wrote a note of its own that took an earlier update's real backup
# for an old leftover; a second cut took the stopped `web` for "did not
# run before". The note now goes only where the later update ends with
# `web` running under its name, and a note the later update keeps carries
# over what the earlier one knew.
class Refusing(Daemon):
    """The daemon answers, and refuses what `refuse` names: "stop" (stop
    and kill) or "run" (`docker run`). `remove_on_stop`: `web` is gone
    once stopped, like a `--rm` container."""
    refuse = None
    remove_on_stop = False

    def stop(self, n, **k):
        if self.refuse == "stop" and not self.down:
            return R(1, "", "Error: cannot stop")
        r = super().stop(n, **k)
        if self.remove_on_stop and not self.down:
            self.state.pop(n, None)
        return r

    def kill(self, n, **k):
        if self.refuse == "stop" and not self.down:
            return R(1, "", "Error: cannot kill")
        return super().kill(n, **k)

    def run(self, args, timeout=None):
        if self.refuse == "run" and not self.down and args[:1] == ["run"]:
            return R(1, "", "Error: cannot create")
        return super().run(args, timeout=timeout)


def age_kept(data, secs):
    """Move the time on the kept note of `web` under `data` back by
    `secs`: a note that has waited that long for a restart. No note, no
    change: the checks that need one say so, red, without a traceback."""
    p = recovery.kept_path(types.SimpleNamespace(
        inflight_file=os.path.join(data, "update_inflight.json")),
        "nas", "web")
    if not os.path.exists(p):
        return
    with open(p, encoding="utf-8") as f:
        rec = json.load(f)
    rec["ts"] -= secs
    with open(p, "w", encoding="utf-8") as f:
        json.dump(rec, f)


def later(first, second, refuse=None, tweak=None, remove_on_stop=False,
          age=0, between=None):
    """An update of `web` cut at `first`, the host back, a later update of
    `web` (cut at `second`, or refused where `refuse` says), the host
    back. `age`: seconds the first update's kept note has waited before
    the later one; `between(d)`: what happens to the containers in
    between. Returns the daemon, the notes' folder (the caller runs the
    start and removes the folder) and what the later update did."""
    data = tempfile.mkdtemp(prefix="f1-later-")
    try:
        d = Refusing(first)
        update_on(d, data)
        kept = "web" in notes(data)
        if age:
            age_kept(data, age)
        if between:
            between(d)
        d.down = False
        d.cut = second
        d.refuse = refuse
        d.remove_on_stop = remove_on_stop
        ok, msg = update_on(d, data, tweak=tweak)
        # The kept note itself: a "starting" end or a rollback leaves
        # the host's journal behind (the start drops it in silence when
        # `web` is there), and `notes` would count that one too.
        left = os.path.exists(recovery.kept_path(types.SimpleNamespace(
            inflight_file=os.path.join(data, "update_inflight.json")),
            "nas", "web"))
        d.down = False
        d.cut = None
        d.refuse = None
        d.remove_on_stop = False
        return d, data, {"kept": kept, "ok": ok, "msg": str(msg),
                         "left": left}
    except Exception:
        shutil.rmtree(data, ignore_errors=True)
        raise


BOTH = SAID["kept_both"]
for _label, _second, _refuse in (
        ("a stop the daemon refused", None, "stop"),
        ("cut at the stop", ("stop", "lost"), None),
        ("cut right after the stop", ("stop", "after"), None)):
    # Both names there: `web` created by the first update, never started,
    # `web_old` the original.
    _d, _data, _u = later(("run", "created"), _second, refuse=_refuse)
    try:
        _said = start_on(_d, _data)
        check(f"both names there, then a later update {_label}: the note "
              "stays for the start",
              _u["kept"] and _u["ok"] is False and _u["left"],
              f"kept {_u['kept']}, ok {_u['ok']}, msg {_u['msg'][:80]!r}, "
              f"left {_u['left']}")
        check(f"…and the start says both are there, touching neither "
              f"({_label})",
              _said == BOTH and "web_old" in _d.state and "web" in _d.state
              and "web" not in notes(_data),
              f"said {_said!r}, state {_d.state}, notes {notes(_data)}")
    finally:
        shutil.rmtree(_data, ignore_errors=True)

# Cut twice: the first cut left `web` stopped, so the second update read
# it as "not running". It ran before the first.
for _second in (("rename", "lost"), ("stop", "after")):
    _d, _data, _u = later(("rename", "lost"), _second)
    try:
        _said = start_on(_d, _data)
        check(f"cut at the rename, then again at {_second}: the start "
              "brings `web` back, it ran before the first update",
              _u["kept"] and _u["left"] and _said == SAID["kept_started"]
              and _d.running() == ["web"] and "web" not in notes(_data),
              f"left {_u['left']}, said {_said!r}, running {_d.running()}, "
              f"notes {notes(_data)}")
    finally:
        shutil.rmtree(_data, ignore_errors=True)


# What the earlier note knew carries over only while the start would
# still act on it, within `recovery.INFLIGHT_TRUST_SECONDS` (follow-up to
# the review of 00272c0, measured with its probe: a note two days old
# alone says "needs a hand", carried into a fresh note it said "started
# again"). An older note adds nothing; the later update's own reading
# stands.
DAY = recovery.INFLIGHT_TRUST_SECONDS
STOPPED = en("recovery_kept_stopped", name="web @nas")
_data = tempfile.mkdtemp(prefix="f1-stale-")
try:
    _d = Refusing(("rename", "lost"))
    update_on(_d, _data)
    age_kept(_data, 2 * DAY)
    _d.down = False
    _d.cut = None
    _said = start_on(_d, _data)
    check("a kept note two days old, alone: the start says `web` needs a "
          "hand and leaves it stopped",
          _said == STOPPED and _d.running() == []
          and "web" not in notes(_data),
          f"said {_said!r}, running {_d.running()}, notes {notes(_data)}")
finally:
    shutil.rmtree(_data, ignore_errors=True)
for _age, _want, _how in (
        (2 * DAY, STOPPED, "says it needs a hand, `web` stays stopped"),
        (DAY - 3600, SAID["kept_started"], "brings `web` back")):
    _d, _data, _u = later(("rename", "lost"), ("rename", "lost"), age=_age)
    try:
        _said = start_on(_d, _data)
        _up = ["web"] if _want == SAID["kept_started"] else []
        check(f"cut at the rename, the note {_age // 3600} h old, then cut "
              f"again: the start {_how}",
              _u["left"] and _said == _want and _d.running() == _up
              and "web" not in notes(_data),
              f"left {_u['left']}, said {_said!r}, running {_d.running()}, "
              f"notes {notes(_data)}")
    finally:
        shutil.rmtree(_data, ignore_errors=True)
# Not `rename_sent`: whether `web_old` is the earlier update's backup
# does not age, and the start only names it — `kept_both` touches
# nothing (F7 Nachtrag, review of 1b2bd87). Both names there, the note
# two days old, a later update cut at the stop: carried with the age
# gate, `web_old` read as an old leftover and the start said `web` needs
# a hand, without naming the original beside it. It says both now.
# This stand-in has no Ids, so no note here carries one; the same cell
# with real Ids, where only the carried `backup_id` tells the two apart,
# is in test_rollback_flap.py (review of 3a7ffd0).
# The later update gets past the note only with the hold switched off:
# since A1 an update leaves a kept `web_old` alone at any age (the real
# update is shown held in test_rollback_flap.py), and this builds the
# note such an update would carry over, for the start to read.
_d, _data, _u = later(("run", "created"), ("stop", "lost"), age=2 * DAY,
                      tweak=lambda c: setattr(c, "_kept_backup",
                                              lambda n, o: ""))
try:
    _said = start_on(_d, _data)
    check("both names there, the note two days old, a later update cut at "
          "the stop: the start names both and touches neither",
          _u["left"] and _said == BOTH and _d.running() == []
          and "web_old" in _d.state and "web" in _d.state
          and "web" not in notes(_data),
          f"left {_u['left']}, said {_said!r}, state {_d.state}, "
          f"notes {notes(_data)}")
finally:
    shutil.rmtree(_data, ignore_errors=True)


# A trade-off, measured and kept: the user starts `web` by hand after the
# first cut and stops it on purpose, and a later update of the stopped
# `web` is cut again. The earlier note is fresh, so its `ran` carries,
# and the start brings `web` back. From the notes this is the same as
# being cut twice in a row (above), where `web` did run before the first.
def _user_ran_and_stopped(d):
    d.state["web"] = "running"
    d.state["web"] = "exited"


_d, _data, _u = later(("rename", "lost"), ("rename", "lost"),
                      between=_user_ran_and_stopped)
try:
    _said = start_on(_d, _data)
    check("cut at the rename, the user ran and stopped `web`, cut again: "
          "the start brings it back (same notes as cut twice)",
          _u["left"] and _said == SAID["kept_started"]
          and _d.running() == ["web"],
          f"left {_u['left']}, said {_said!r}, running {_d.running()}")
finally:
    shutil.rmtree(_data, ignore_errors=True)


def _starting(c):
    c._wait_healthy = lambda name, **kw: ("starting", "running", "starting")


# Where a later update ends with `web` running under its name, the note
# goes: a `web` the user stops after that stays stopped.
for _label, _kw in (
        ("went through", {}),
        ("went through, still starting", {"tweak": _starting}),
        ("was rolled back and started", {"refuse": "run"}),
        ("found `web` removed at the stop and recreated it",
         {"remove_on_stop": True})):
    _d, _data, _u = later(("rename", "lost"), None, **_kw)
    try:
        _ran = _d.running()
        _d.state["web"] = "exited"          # the user stops it, on purpose
        _said = start_on(_d, _data)
        check(f"cut at the rename, then a later update that {_label}: "
              "`web` ran, the note went with it",
              _u["kept"] and _ran == ["web"] and not _u["left"],
              f"kept {_u['kept']}, ok {_u['ok']} {_u['msg'][:80]!r}, "
              f"running {_ran}, left {_u['left']}")
        check(f"…and a `web` the user stopped after that stays stopped, "
              f"nothing said at start ({_label})",
              _said == "" and _d.running() == [],
              f"said {_said!r}, running {_d.running()}")
    finally:
        shutil.rmtree(_data, ignore_errors=True)


# ── 7. A host that does not answer at start (A12) ───────────────────────
import recovery                                             # noqa: E402

_data = tempfile.mkdtemp(prefix="f1-a12-")
try:
    cfg = types.SimpleNamespace(
        inflight_file=os.path.join(_data, "update_inflight.json"))
    import time as _time
    journal = recovery.inflight_path(cfg, "nas")
    with open(journal, "w", encoding="utf-8") as f:
        json.dump({"name": "web", "old_name": "web_old", "host": "nas",
                   "ts": _time.time()}, f)
    deaf = types.SimpleNamespace(ps=lambda **k: R(1, "", "ssh: refused"))
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        said = recovery.recover_interrupted_update(cfg, deaf, en, host="nas")
    check("a host that does not answer at start: the message says nothing "
          "was tried and the next start tries again",
          said == en("recovery_host_unreachable", name="web @nas",
                     old="web_old"), f"said {said!r}")
    check("…not that it needs a hand",
          en("recovery_failed", name="web @nas", old="web_old") not in said,
          f"said {said!r}")
    check("…the journal stays", os.path.exists(journal))
    check("…and the CLI's words go to the log", "could not list" in
          log.getvalue(), f"log {log.getvalue()!r}")
    # The other direction: a rename that was tried and failed still says
    # it needs a hand.
    refuse = types.SimpleNamespace(
        ps=lambda **k: R(0, "web_old\n"),
        rename=lambda a, b, **k: R(1, "", "no"))
    said = recovery.recover_interrupted_update(cfg, refuse, en, host="nas")
    check("…and a rename that was tried and failed still says it needs a "
          "hand", said == en("recovery_failed", name="web @nas",
                             old="web_old"), f"said {said!r}")
    # Three notes on a host that does not answer at start: one listing,
    # one wait. Each note used to list the host again, so k kept notes cost
    # k+1 timeouts (review of ca5bf8e, read).
    with open(journal, "w", encoding="utf-8") as f:
        json.dump({"name": "web", "old_name": "web_old", "host": "nas",
                   "ts": _time.time()}, f)
    for n in ("db", "cache"):
        with open(recovery.kept_path(cfg, "nas", n), "w",
                  encoding="utf-8") as f:
            json.dump({"name": n, "old_name": f"{n}_old", "host": "nas",
                       "ts": _time.time()}, f)
    asked = []

    def _slow_ps(**k):
        asked.append(1)
        raise subprocess.TimeoutExpired(["docker", "ps"], 30)
    with contextlib.redirect_stdout(io.StringIO()):
        said = recovery.recover_interrupted_updates(
            cfg, [types.SimpleNamespace(
                name="nas", backend=types.SimpleNamespace(ps=_slow_ps))], en)
    check("a dead host with its journal and two kept notes is asked once "
          "at start", len(asked) == 1, f"asked {len(asked)}×")
    check("…and each note still gets its line",
          said.split("\n") == [
              en("recovery_host_unreachable", name=f"{n} @nas",
                 old=f"{n}_old") for n in ("web", "cache", "db")],
          f"said {said!r}")
    check("…and every note stays", sorted(notes(_data)) ==
          ["cache", "db", "web"], f"notes {notes(_data)}")
    # A host literally named `kept`: its journal is
    # `update_inflight.kept.json`, which starts like a kept note. It was
    # read twice — once as the host's journal, once as a kept note.
    journal_k = recovery.inflight_path(cfg, "kept")
    with open(journal_k, "w", encoding="utf-8") as f:
        json.dump({"name": "web", "old_name": "web_old", "host": "kept",
                   "ts": _time.time()}, f)
    asked.clear()
    with contextlib.redirect_stdout(io.StringIO()):
        said = recovery.recover_interrupted_updates(
            cfg, [types.SimpleNamespace(
                name="kept", backend=types.SimpleNamespace(ps=_slow_ps))], en)
    check("a host named `kept`: its journal is read once, not also as a "
          "kept note",
          said == en("recovery_host_unreachable", name="web @kept",
                     old="web_old"),
          f"said {said!r}")
    check("…and kept_paths does not list it",
          recovery.kept_paths(cfg, "kept") == [],
          f"{recovery.kept_paths(cfg, 'kept')}")
    langs = sorted(f[:-5] for f in os.listdir(
        os.path.join(HERE, "..", "app", "lang")) if f.endswith(".json"))
    missing = []
    for lang in langs:
        with open(os.path.join(HERE, "..", "app", "lang", f"{lang}.json"),
                  encoding="utf-8") as f:
            table = json.load(f)
        for key, holes in (("recovery_host_unreachable", ("{name}",)),
                           ("recovery_kept_both", ("{name}", "{old}")),
                           ("recovery_kept_started", ("{name}",)),
                           ("recovery_kept_stopped", ("{name}",)),
                           ("recovery_kept_start_unanswered",
                            ("{name}",)),
                           ("update_host_dead", ("{line}", "{names}"))):
            v = table.get(key, "")
            if not v or any(h not in v for h in holes):
                missing.append(f"{lang}:{key}")
        # It names no backup: at a stop that got no answer there is none
        # (F1 Nachtrag, the matrix's stop rows).
        if "{old}" in table.get("recovery_host_unreachable", "{old}"):
            missing.append(f"{lang}:recovery_host_unreachable names {{old}}")
    check(f"…the new sentences in all {len(langs)} languages, with their "
          "placeholders", len(langs) == 16 and not missing,
          f"missing {missing!r}")
finally:
    shutil.rmtree(_data, ignore_errors=True)


# ── 8. The scheduled pass asks every host itself (A78, A86) ─────────────
import scheduler                                            # noqa: E402


class Clock:
    t = 50000.0

    @classmethod
    def monotonic(cls):
        return cls.t


class PassChecker:
    def __init__(self, fail=None):
        self.fail, self.checks = fail, 0

    def check_all(self, **k):
        self.checks += 1
        if self.fail is not None:
            raise self.fail
        return []


_real_time = hostslib.time
hostslib.time = Clock
try:
    nas = types.SimpleNamespace(name="nas", is_local=False,
                                endpoint="ssh://nas")
    s = scheduler.Scheduler.__new__(scheduler.Scheduler)
    s.hosts = types.SimpleNamespace(get=lambda n: nas if n == "nas" else None)
    s.bot = types.SimpleNamespace(t=en)
    TIMEOUT = subprocess.TimeoutExpired(["docker", "-H", "ssh://nas", "ps"],
                                        30)

    hostslib.forget_unreachable()
    hostslib.remember(nas, "timed out")     # a read found it dead just now
    ck = PassChecker()
    try:
        s._check_host(ck, "nas")
        raised = None
    except Exception as e:                                  # noqa: BLE001
        raised = e
    check("the scheduled pass asks a host a read found dead a moment ago",
          ck.checks == 1 and raised is None,
          f"checks {ck.checks}, raised {raised!r}")
    check("…and its answer clears the memory for everyone",
          hostslib.remembered_dead(nas) is None)

    hostslib.forget_unreachable()
    ck = PassChecker(fail=TIMEOUT)
    try:
        s._check_host(ck, "nas")
        raised = None
    except Exception as e:                                  # noqa: BLE001
        raised = e
    check("…a fresh failure is raised for the pass to report",
          ck.checks == 1 and isinstance(raised, subprocess.TimeoutExpired),
          f"raised {raised!r}")
    check("…and remembered as before, for the chats and the Web",
          hostslib.remembered_dead(nas) is not None)
    ck2 = PassChecker()
    try:
        s._check_host(ck2, "nas")
    except Exception:                                       # noqa: BLE001
        pass
    check("…and the next pass asks again, in the cooldown too",
          ck2.checks == 1, f"checks {ck2.checks}")
    # A read still skips it (the other direction: the memory itself is
    # unchanged for the chats).
    hostslib.forget_unreachable()
    hostslib.remember(nas, "timed out")
    import container_flags                                  # noqa: E402
    ck3 = PassChecker()
    walk = container_flags.check_on_hosts(
        [nas], checker_for=lambda h: ck3, use_cache=True, t=en)
    check("…while a chat's read still skips it in its cooldown",
          ck3.checks == 0
          and isinstance(walk[0].error, hostslib.StillUnreachable))
finally:
    hostslib.time = _real_time
    hostslib.forget_unreachable()


# ── 9. What a skipped host's words still say ────────────────────────────
# Since F1 neither chat shows a skipped host's remembered words — both
# say UX5's sentence. They still reach the Web's status page and a
# `StillUnreachable`'s text, through `hosts.skipped_words`.
_argv = ("Command '['docker', '-H', 'ssh://nas', 'ps', '-q']' timed out "
         "after 30 seconds")
check("a skipped host's remembered argv is said as the timeout, with the "
      "seconds until the next try",
      hostslib.skipped_words(_argv, 60, t=en)
      == "no answer within 30 seconds (from the last try, not asked again "
         "for 60s)", f"{hostslib.skipped_words(_argv, 60, t=en)!r}")


failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
