#!/usr/bin/env python3
"""Never two Docksentry on the same data (F11, 02.12.2026).

A reboot or a Docker restart inside the self-update watch kills the
`--rm` helper. With `restart: always` (or Podman's boot unit) both
`<own>` and `<own>_old` come back up on one data directory: both poll
Telegram, both schedule updates. The start looks at its own pair first
now. Driven here through the real `main.main()` with the daemon stood
in (its answers, never the decision), for both sides:

- I am `ds_old` and `ds` runs: my restart policy goes to `no`, a note
  for `ds` goes into the data directory, nothing else does, and I exit
  before anything else of the start runs. Where the daemon refuses the
  policy (Podman 4.9, measured) I have it stop me.
- I am `ds` and `ds_old` runs: its policy goes to `no`, it is stopped
  and never removed, and the start message says so — in 16 languages,
  and on the stop's own exit marker the start does not take as its own.

Each with its counter-direction: a helper still watching, no sibling, a
stopped sibling, a sibling on other data, a `ds` in a restart loop, and
a daemon that does not answer (normal start, one log line).
"""
import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
sys.path.insert(0, APP)

import container_backend  # noqa: E402
import main as _main  # noqa: E402
from i18n import get_translator  # noqa: E402

checks = {}
LANGS = sorted(f[:-5] for f in os.listdir(os.path.join(APP, "lang"))
               if f.endswith(".json"))
KEYS = ("pair_old_stopped", "pair_old_stopped_policy", "pair_old_running")
NOTE = "pair_stepped_down.json"
SOURCE = "/srv/ds-data"

NEW_ID = "ab" * 32
OLD_ID = "cd" * 32
HELPER_ID = "ef" * 32


class CP:
    def __init__(self, rc, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


class Daemon(container_backend.ContainerBackend):
    """The container daemon, stood in: containers by name, what it was
    asked, and what it refuses."""
    cli_binary = "docker"

    def __init__(self, containers, silent=False, refuse=(), on_stop=None):
        self.c = containers
        self.silent = silent
        self.refuse = set(refuse)
        self.on_stop = on_stop
        self.calls = []
        self.term_at_stop = None

    def find(self, ref):
        for name, c in self.c.items():
            if ref in (name, "/" + name, c["Id"]) or (
                    len(ref) >= 12 and c["Id"].startswith(ref)):
                return name, c
        return None, None

    def run(self, args, *, timeout=None, **kw):
        args = list(args)
        self.calls.append(args)
        if self.silent:
            raise subprocess.TimeoutExpired(args, timeout or 10)
        verb = args[0]
        if verb == "inspect":
            rest, fmt = args[1:], None
            if rest[:1] in (["--format"], ["-f"]):
                fmt, rest = rest[1], rest[2:]
            found = []
            for ref in rest:
                if f"inspect:{ref}" in self.refuse:
                    return CP(1, "", "Cannot connect to the Docker daemon at "
                                     "unix:///var/run/docker.sock\n")
                name, c = self.find(ref)
                if c is None:
                    return CP(1, "", f"Error: No such object: {ref}\n")
                found.append((name, c))
            if fmt is None:
                return CP(0, json.dumps([self._ins(n, c) for n, c in found]))
            if fmt == "{{.Id}}":
                return CP(0, "".join(c["Id"] + "\n" for _, c in found))
            if fmt == "{{.State.Running}}":
                return CP(0, "".join(
                    ("true" if c["running"] else "false") + "\n"
                    for _, c in found))
            if fmt == "{{.Name}}":
                return CP(0, "".join("/" + n + "\n" for n, _ in found))
            if fmt == "{{.Id}}|{{.Config.Hostname}}":
                return CP(0, "".join(f"{c['Id']}|{c['Id'][:12]}\n"
                                     for _, c in found))
            return CP(1, "", f"unsupported format {fmt}")
        if verb == "ps":
            return CP(0, "".join(c["Id"] + "\n" for c in self.c.values()
                                 if c["running"]))
        if verb == "update":
            name, c = self.find(args[-1])
            if "update" in self.refuse:
                return CP(1, "", "Error response from daemon: Not Found\n")
            if c is None:
                return CP(1, "", f"Error: No such container: {args[-1]}\n")
            c["policy"] = args[1].split("=", 1)[1]
            return CP(0, args[-1] + "\n")
        if verb == "stop":
            name, c = self.find(args[-1])
            self.term_at_stop = signal.getsignal(signal.SIGTERM)
            if "stop" in self.refuse:
                return CP(1, "", "Error response from daemon: cannot stop\n")
            if c is None:
                return CP(1, "", f"Error: No such container: {args[-1]}\n")
            c["running"] = False
            c["restarting"] = False
            if self.on_stop:
                self.on_stop(name)
            return CP(0, args[-1] + "\n")
        if verb in ("rm", "rename", "kill", "start", "run", "restart"):
            return CP(1, "", f"the stand-in refuses {verb}\n")
        return CP(1, "", f"unknown verb {verb}\n")

    @staticmethod
    def _ins(name, c):
        return {"Id": c["Id"], "Name": "/" + name,
                "State": {"Running": c["running"],
                          "Restarting": c.get("restarting", False)},
                "HostConfig": {"RestartPolicy": {"Name": c["policy"]}},
                "Mounts": ([] if c.get("source") is None else
                           [{"Type": "bind", "Source": c["source"],
                             "Destination": c["data"]}]),
                "Config": {"Hostname": c["Id"][:12]}}

    def verbs(self, verb, name=None):
        return [a for a in self.calls
                if a[0] == verb and (name is None or a[-1] == name)]


class Reached(Exception):
    """The start went on past the pair check: the first thing after it
    that touches the data directory was reached."""


class Fake:
    """Whatever the rest of the start builds, stood in."""

    def __init__(self, *a, **k):
        pass

    def __getattr__(self, name):
        return Fake()

    def __call__(self, *a, **k):
        return Fake()

    def __iter__(self):
        return iter(())

    def __bool__(self):
        return False


class Bot(Fake):
    told = []

    def announce_urgent(self, text, skip=()):
        Bot.told.append(text)

    def listen(self, *a, **k):
        return None


class Hosts(Fake):
    def __init__(self, *a, **k):
        self.local = Fake()
        self.is_multi = False
        self.names = ["local"]


def containers(me, sibling=None, sibling_running=True, sibling_restarting=False,
               sibling_source=SOURCE, helper=False, data=None,
               my_source=SOURCE):
    """`me` is "ds" or "ds_old"; the sibling is the other one. A source
    of None is a data directory that is no mount."""
    other = "ds_old" if me == "ds" else "ds"
    out = {me: {"Id": NEW_ID if me == "ds" else OLD_ID, "running": True,
                "policy": "always", "data": data, "source": my_source}}
    if sibling:
        out[other] = {"Id": OLD_ID if me == "ds" else NEW_ID,
                      "running": sibling_running,
                      "restarting": sibling_restarting,
                      "policy": "always", "data": data,
                      "source": sibling_source}
    if helper:
        out["ds_updater"] = {"Id": HELPER_ID, "running": True,
                             "policy": "no", "data": data}
    return out


@contextlib.contextmanager
def patched(daemon, full):
    """`main.main()` with the daemon stood in, and with everything after
    the pair check either stopped at its first step (`full` False) or
    stood in so the start runs to its end."""
    import hosts
    import recovery
    import reaper
    import discord_bot
    import web_ui
    import audit
    saved = []

    def put(mod, name, value):
        saved.append((mod, name, getattr(mod, name)))
        setattr(mod, name, value)

    def get_backend(config):
        container_backend._default_backend = daemon
        return daemon
    put(container_backend, "get_backend", get_backend)
    put(container_backend, "_default_backend", daemon)
    if full:
        Bot.told = []
        put(_main, "TelegramBot", Bot)
        for name in ("ContainerStore", "UpdateEngine", "Scheduler",
                     "Notifier", "Broadcast"):
            put(_main, name, Fake)
        put(hosts, "build_hosts", lambda *a, **k: Hosts())
        put(recovery, "recover_interrupted_updates", lambda *a, **k: "")
        put(reaper, "start", lambda *a, **k: None)
        put(discord_bot, "DiscordBot", Fake)
        put(web_ui, "WebUI", Fake)
        put(audit, "AuditLog", Fake)
    else:
        def stop_here(*a, **k):
            raise Reached()
        put(_main, "ContainerStore", stop_here)
    handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for mod, name, value in reversed(saved):
            setattr(mod, name, value)
        for s, h in handlers.items():
            signal.signal(s, h)


def start(me, full=False, lang="en", prep=None, **kw):
    """One start of `me` against a stood-in daemon. Returns a dict:
    `exit` (SystemExit code or None), `reached` (the start went on),
    `daemon`, `out` (stdout), `data` (files in the data directory),
    `told` (start notices, full runs only), `error` (anything else)."""
    data = tempfile.mkdtemp(prefix="f11_")
    refuse = kw.pop("refuse", ())
    silent = kw.pop("silent", False)
    on_stop = kw.pop("on_stop", None)
    daemon = Daemon(containers(me, data=data, **kw), silent=silent,
                    refuse=refuse,
                    on_stop=(lambda n: on_stop(data, n)) if on_stop else None)
    if prep:
        prep(data)
    before = set(os.listdir(data))
    env = {"DATA_DIR": data, "WEB_UI": "true", "LANGUAGE": lang,
           "HOSTNAME": daemon.c[me]["Id"][:12],
           "DOCKER_CONFIG": os.path.join(data, ".docker-cfg"),
           "BOT_TOKEN": "", "CHAT_ID": ""}
    old_env = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    res = {"exit": None, "reached": False, "daemon": daemon, "error": None,
           "dir": data}
    buf = io.StringIO()
    try:
        with patched(daemon, full), contextlib.redirect_stdout(buf):
            try:
                _main.main()
                res["reached"] = True
            except SystemExit as e:
                res["exit"] = e.code
            except Reached:
                res["reached"] = True
    except Exception as e:                                  # noqa: BLE001
        res["error"] = f"{type(e).__name__}: {e}"
    finally:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    res["out"] = buf.getvalue()
    res["before"] = before
    res["data"] = set(os.listdir(data))
    res["told"] = list(Bot.told) if full else []
    try:
        with open(os.path.join(data, NOTE), encoding="utf-8") as f:
            res["note"] = json.load(f)
    except (OSError, ValueError):
        res["note"] = None
    shutil.rmtree(data, ignore_errors=True)
    return res


def acted(r, name):
    d = r["daemon"]
    return bool(d.verbs("update", name) or d.verbs("stop", name))


def safe(fn):
    try:
        return bool(fn())
    except Exception as e:                                  # noqa: BLE001
        print(f"      → {type(e).__name__}: {e}")
        return False


# ── I am ds_old, ds runs: I step down ──────────────────────────────
r = start("ds_old", sibling=True)
checks["ds_old beside a running ds on the same data exits, code 0"] = (
    r["exit"] == 0 and not r["reached"] and r["error"] is None)
checks["…its own restart policy went to no first"] = safe(
    lambda: r["daemon"].c["ds_old"]["policy"] == "no")
checks["…and it leaves ds alone: no update, no stop of ds"] = not acted(r, "ds")
checks["…it leaves a note for ds, and nothing else in the data directory"] = (
    r["data"] - r["before"] == {NOTE}
    and safe(lambda: r["note"]["name"] == "ds" and r["note"]["old"] == "ds_old"
             and r["note"]["restart_off"] is True))
checks["…and does not have itself stopped where the policy went to no"] = (
    not r["daemon"].verbs("stop", "ds_old"))

r = start("ds_old", sibling=True, refuse={"update"})
checks["ds_old where the daemon refuses the restart policy (Podman 4.9) "
       "has the daemon stop it, then exits"] = (
    r["exit"] == 0 and bool(r["daemon"].verbs("stop", "ds_old"))
    and not acted(r, "ds"))
checks["…and its note says the policy is unchanged"] = safe(
    lambda: r["note"]["restart_off"] is False)
checks["…with a SIGTERM handler set before that stop (PID 1 ignores a "
       "signal it has no handler for)"] = (
    r["daemon"].term_at_stop not in (None, signal.SIG_DFL, signal.SIG_IGN))

# counter-directions on the ds_old side
r = start("ds_old", sibling=True, helper=True)
checks["ds_old with a helper still watching: normal start, nothing touched"] = (
    r["reached"] and r["exit"] is None and not acted(r, "ds_old")
    and not acted(r, "ds") and r["note"] is None)
r = start("ds_old", sibling=False)
checks["ds_old without a ds: normal start, nothing touched"] = (
    r["reached"] and not acted(r, "ds_old") and r["note"] is None)
r = start("ds_old", sibling=True, sibling_running=False)
checks["ds_old beside a stopped ds: normal start, nothing touched"] = (
    r["reached"] and not acted(r, "ds_old") and not acted(r, "ds"))
r = start("ds_old", sibling=True, sibling_restarting=True)
checks["ds_old beside a ds in a restart loop stays (a ds that cannot "
       "stay up is no reason to leave)"] = (
    r["reached"] and not acted(r, "ds_old") and not acted(r, "ds"))
r = start("ds_old", sibling=True, sibling_source="/srv/other")
checks["ds_old beside a ds on other data: normal start, nothing touched"] = (
    r["reached"] and not acted(r, "ds_old") and not acted(r, "ds"))
r = start("ds_old", sibling=True, sibling_source=None, my_source=None)
checks["ds_old beside a ds where neither keeps its data on a mount: "
       "nothing touched"] = (
    r["reached"] and not acted(r, "ds_old") and not acted(r, "ds"))
r = start("ds_old", sibling=True, refuse={"inspect:ds"})
checks["ds_old where the daemon answers about me but not about ds: "
       "normal start, one log line"] = (
    r["reached"] and not acted(r, "ds_old") and not acted(r, "ds")
    and sum("Single-instance check" in ln
            for ln in r["out"].splitlines()) == 1)
r = start("ds_old", sibling=True, silent=True)
checks["ds_old with a daemon that does not answer: normal start"] = (
    r["reached"] and r["exit"] is None and not acted(r, "ds_old")
    and r["note"] is None)
checks["…and says so in one log line"] = (
    sum("Single-instance check" in ln for ln in r["out"].splitlines()) == 1
    and "did not answer" in r["out"])

# ── I am ds, ds_old runs: I stop it and keep it ───────────────────
r = start("ds", sibling=True)
checks["ds beside a running ds_old on the same data starts normally"] = (
    r["reached"] and r["exit"] is None and r["error"] is None)
checks["…after ds_old's restart policy went to no"] = safe(
    lambda: r["daemon"].c["ds_old"]["policy"] == "no")
checks["…and ds_old was stopped before the rest of the start"] = safe(
    lambda: r["daemon"].c["ds_old"]["running"] is False
    and bool(r["daemon"].verbs("stop", "ds_old")))
checks["…and kept: never removed, renamed or killed"] = not any(
    a[0] in ("rm", "rename", "kill") for a in r["daemon"].calls)
checks["…and ds itself untouched"] = not acted(r, "ds")

r = start("ds", sibling=True, sibling_restarting=True)
checks["ds beside a ds_old in a restart loop stops it too"] = safe(
    lambda: r["daemon"].c["ds_old"]["policy"] == "no"
    and bool(r["daemon"].verbs("stop", "ds_old")))

# counter-directions on the ds side
r = start("ds", sibling=True, helper=True)
checks["ds with a helper still watching: nothing touched"] = (
    r["reached"] and not acted(r, "ds_old")
    and r["daemon"].c["ds_old"]["running"] is True)
r = start("ds", sibling=False)
checks["ds without a ds_old: nothing touched"] = (
    r["reached"] and not r["daemon"].verbs("update")
    and not r["daemon"].verbs("stop"))
r = start("ds", sibling=True, sibling_running=False)
checks["ds beside a stopped ds_old: nothing touched"] = (
    r["reached"] and not acted(r, "ds_old"))
r = start("ds", sibling=True, sibling_source="/srv/other")
checks["ds beside a ds_old on other data: nothing touched"] = (
    r["reached"] and not acted(r, "ds_old")
    and r["daemon"].c["ds_old"]["running"] is True)
r = start("ds", sibling=True, silent=True)
checks["ds with a daemon that does not answer: normal start, one log line"] = (
    r["reached"] and r["exit"] is None
    and sum("Single-instance check" in ln for ln in r["out"].splitlines()) == 1)

# ── what the start of ds says ──────────────────────────────────────
EN = get_translator("en")


def said(r, key, lang="en", name="ds", old="ds_old"):
    text = get_translator(lang)(key, name=name, old=old)
    return text != key and any(text in m for m in r["told"])


def said_none(r):
    return not any(said(r, k) for k in KEYS)


r = start("ds", sibling=True, full=True)
checks["the start of ds says it stopped and kept ds_old"] = (
    r["error"] is None and said(r, "pair_old_stopped"))
r = start("ds", sibling=True, full=True, refuse={"update"})
checks["…and where the policy stayed, that a reboot may bring it back"] = (
    said(r, "pair_old_stopped_policy") and not said(r, "pair_old_stopped"))
r = start("ds", sibling=True, full=True, refuse={"stop"})
checks["…and where the daemon would not stop it, to stop it by hand"] = (
    said(r, "pair_old_running") and not said(r, "pair_old_stopped"))
r = start("ds", sibling=False, full=True)
checks["…and nothing of the kind without a ds_old"] = (
    r["error"] is None and bool(r["told"]) and said_none(r))
r = start("ds", sibling=True, helper=True, full=True)
checks["…nor while a helper watches"] = (
    r["error"] is None and said_none(r))


def stepped_down(age, name="ds"):
    def prep(data):
        with open(os.path.join(data, NOTE), "w", encoding="utf-8") as f:
            json.dump({"name": name, "old": "ds_old", "restart_off": True,
                       "ts": time.time() - age}, f)
    return prep


r = start("ds", sibling=True, sibling_running=False, full=True,
          prep=stepped_down(30))
checks["a ds_old that stepped down itself: ds says it at its start"] = (
    said(r, "pair_old_stopped") and NOTE not in r["data"])
r = start("ds", sibling=True, sibling_running=False, full=True,
          prep=stepped_down(30, name="web"))
checks["…not from a note about another pair"] = (
    r["error"] is None and said_none(r))
r = start("ds", sibling=True, sibling_running=False, full=True,
          prep=stepped_down(3 * 24 * 3600))
checks["…not from a note three days old, which goes"] = (
    r["error"] is None and said_none(r) and NOTE not in r["data"])


def old_stops_like_docksentry(data, name):
    """ds_old's own shutdown writes the exit marker into the shared data
    directory when it is stopped."""
    if name == "ds_old":
        with open(os.path.join(data, "last_exit.json"), "w") as f:
            json.dump({"reason": "signal", "signal": "SIGTERM",
                       "ts": time.time(), "done": True}, f)


def no_marker(data):
    # A version file and no exit marker. With ds_old running beside ds on
    # the same data that is no proof of a kill: after a clean reboot that
    # brought ds_old up first, ds_old's own start has read and removed
    # the marker ds's shutdown wrote. After a power cut it looks the same.
    with open(os.path.join(data, "version_state.json"), "w") as f:
        json.dump({"version": "0.0.1"}, f)


def marker_before(data):
    # ds's own marker is still there when ds looks: a stop that was cut
    # short (done false), on a signal ds_old's stop doesn't send.
    no_marker(data)
    with open(os.path.join(data, "last_exit.json"), "w") as f:
        json.dump({"reason": "signal", "signal": "SIGINT",
                   "ts": time.time(), "done": False}, f)


r = start("ds", sibling=True, full=True, prep=no_marker,
          on_stop=old_stops_like_docksentry)
checks["no marker while ds_old ran on the same data: neither a hard kill "
       "nor ds_old's stop is told as ds's own exit"] = (
    r["error"] is None and said(r, "pair_old_stopped")
    and not any(EN("startup_hard_kill") in m for m in r["told"])
    and not any("SIGTERM" in m for m in r["told"]))
r = start("ds", sibling=True, full=True, prep=marker_before,
          on_stop=old_stops_like_docksentry)
checks["…a marker ds found is put back over the one ds_old's stop wrote"] = (
    r["error"] is None and said(r, "pair_old_stopped")
    and any(EN("startup_killed_stopping") in m for m in r["told"])
    and not any(EN("startup_hard_kill") in m for m in r["told"])
    and not any("SIGTERM" in m for m in r["told"]))

# counter-direction: without a ds_old running beside ds on the same data,
# a missing marker is still the hard kill it always was (#62, #2)
r = start("ds", sibling=False, full=True, prep=no_marker)
checks["…without a ds_old, a missing marker is still told as a hard kill"] = (
    r["error"] is None and said_none(r)
    and any(EN("startup_hard_kill") in m for m in r["told"]))
r = start("ds", sibling=True, sibling_source="/srv/other", full=True,
          prep=no_marker)
checks["…and beside a ds_old on other data, too"] = (
    r["error"] is None and not acted(r, "ds_old")
    and any(EN("startup_hard_kill") in m for m in r["told"]))

# The update was announced at ds's first start, before the reboot. A
# ds_old that came up first has rewritten the version file with its own
# version since (2.19.x does that at every start), so the file says
# "older" once more: no second "Docksentry updated" next to the pair
# sentence.
from version import VERSION as NEW_VERSION  # noqa: E402


def updated(r):
    head = EN("whatsnew_title", old="0.0.1", new=NEW_VERSION)
    return any(head in m for m in r["told"])


r = start("ds", sibling=True, full=True, prep=no_marker)
checks["ds that stopped a running ds_old does not announce the update "
       "again from the version file ds_old rewrote"] = (
    r["error"] is None and said(r, "pair_old_stopped") and not updated(r))
r = start("ds", sibling=True, full=True, prep=no_marker, refuse={"stop"})
checks["…nor where the daemon would not stop it"] = (
    r["error"] is None and said(r, "pair_old_running") and not updated(r))
r = start("ds", sibling=False, full=True, prep=no_marker)
checks["…counter-direction: without a ds_old, an older version file is "
       "announced"] = r["error"] is None and updated(r)


def note_and_older(data):
    stepped_down(30)(data)
    no_marker(data)


r = start("ds", sibling=True, sibling_running=False, full=True,
          prep=note_and_older)
checks["…and after a ds_old that stepped down itself (it exits before it "
       "writes anything else), too"] = (
    r["error"] is None and said(r, "pair_old_stopped") and updated(r))

# 16 languages, through the start
for lang in LANGS:
    r = start("ds", sibling=True, full=True, lang=lang)
    checks[f"{lang}: the start says it, in its own words"] = (
        said(r, "pair_old_stopped", lang=lang)
        and (lang == "en" or get_translator(lang)("pair_old_stopped",
                                                  name="ds", old="ds_old")
             != EN("pair_old_stopped", name="ds", old="ds_old")))

for lang in LANGS:
    with open(os.path.join(APP, "lang", f"{lang}.json"), encoding="utf-8") as f:
        d = json.load(f)
    checks[f"{lang}: all three sentences, names in backticks"] = all(
        "`{old}`" in d.get(k, "") and "`{name}`" in d.get(k, "")
        for k in KEYS)

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
