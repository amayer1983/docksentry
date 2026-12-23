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
stopped sibling, a sibling on other data, and a daemon that does not
answer (normal start, one log line). A `ds` that does not stay up (a
restart loop, unhealthy) is taken back by `ds_old` since F12 — since
F13 only with proof in the helper log that a watch of that very `ds`
was cut off; without it nothing is touched.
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
import types

APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
sys.path.insert(0, APP)

import container_backend  # noqa: E402
import main as _main  # noqa: E402
import selfupdate  # noqa: E402
import single_instance  # noqa: E402
from i18n import get_translator  # noqa: E402

# The "stays up" watch of `ds` (F12) without the real thirty seconds; an
# older tree has neither.
single_instance.SLEEP = lambda s: None
STAY = getattr(selfupdate, "STAY_FORMAT", None)
# `<n>` watching itself after a start with an open proof (delta audit
# over F13), in place instead of in a thread of its own.
single_instance.SPAWN = lambda fn: fn()

checks = {}
EN0 = get_translator("en")
import version as _version  # noqa: E402
LANGS = sorted(f[:-5] for f in os.listdir(os.path.join(APP, "lang"))
               if f.endswith(".json"))
KEYS = ("pair_old_stopped", "pair_old_stopped_policy", "pair_old_stopped_off",
        "pair_old_running", "pair_old_running_policy")
NOTE = "pair_stepped_down.json"
SOURCE = "/srv/ds-data"

#: The helper log, and the file a start inside the watch keeps who asked
#: in (F13).
LOG = "selfupdate_helper.log"
WATCH_REPLY = "selfupdate_watch_reply.json"
WATCH = selfupdate.HELPER_WATCH_LINE
#: The line a helper since F16 writes after the watch line, followed by
#: the old container's health before the stop. The words stand here too,
#: so the checks run (and fail) on a tree from before it.
H0 = getattr(selfupdate, "HELPER_H0_LINE",
             "Selfupdate: health of the old container before the stop:")

NEW_ID = "ab" * 32
OLD_ID = "cd" * 32
HELPER_ID = "ef" * 32


class CP:
    def __init__(self, rc, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


class Killed(BaseException):
    """The process is gone at that call (SIGKILL, a power cut): nothing
    after it runs, no `except Exception` answers it (C11)."""


class Daemon(container_backend.ContainerBackend):
    """The container daemon, stood in: containers by name, what it was
    asked, and what it refuses."""
    cli_binary = "docker"

    def __init__(self, containers, silent=False, refuse=(), on_stop=None,
                 term_on=None, during_watch=None, images=(), dark_first=None,
                 helper_gone_after=None, dark_nth=None):
        self.c = containers
        # `dark_nth`: {name: {k, ...}}, the k-th inspect of that name (from
        # 1) gets no answer.
        self.dark_nth = {k: set(v) for k, v in (dark_nth or {}).items()}
        self.asked_of = {}
        # `dark_first`: {name: n}, the first n inspects of that name get
        # no answer, the ones after do (C4: no answer at the boot, an
        # answer later).
        self.dark_first = dict(dark_first or {})
        # The helper is gone (killed, --rm) after that many questions
        # about it (C4: a helper that dies while the new version runs).
        self.helper_gone_after = helper_gone_after
        self.helper_asked = 0
        # Names of images (or volumes) that exist beside the containers:
        # an `inspect` without `--type container` answers for them where
        # no container has the name (read-only check on Docker 29.5.3:
        # `inspect -f '{{.State.Running}}'` of an image exits 1; the error
        # text here is the stand-in's own, only the exit code is taken).
        self.images = set(images)
        # Called once at the first "stays up" look: what happens beside
        # the watch, such as the other one ending the proof (F15).
        self.during_watch = during_watch
        # A stop (SIGTERM) that comes at this verb's first call: the
        # handler set then is called, as the kernel would (delta audit
        # over F13).
        self.term_on = term_on
        self.silent = silent
        self.refuse = set(refuse)
        self.on_stop = on_stop
        self.calls = []
        self.term_at_stop = None
        # The SIGTERM handler at each verb's first call (F13).
        self.term_at = {}

    def find(self, ref):
        for name, c in self.c.items():
            if ref in (name, "/" + name, c["Id"]) or (
                    len(ref) >= 12 and c["Id"].startswith(ref)):
                return name, c
        return None, None

    def run(self, args, *, timeout=None, **kw):
        """`before:<verb>` / `after:<verb>` in `refuse`: the process dies
        before the daemon is asked, or after it did it and before the
        answer is read (C11)."""
        verb = args[0]
        if f"before:{verb}" in self.refuse:
            self.calls.append(list(args))
            raise Killed()
        r = self._run(args, timeout=timeout, **kw)
        if f"after:{verb}" in self.refuse:
            raise Killed()
        return r

    def _run(self, args, *, timeout=None, **kw):
        args = list(args)
        self.calls.append(args)
        _key = "stay" if args[:2] == ["inspect", "--format"] and STAY and (
            STAY in args) else args[0]
        self.term_at.setdefault(_key, signal.getsignal(signal.SIGTERM))
        if self.during_watch and _key == "stay":
            _w, self.during_watch = self.during_watch, None
            _w()
        if self.term_on and _key == self.term_on:
            self.term_on = None
            _h = signal.getsignal(signal.SIGTERM)
            if callable(_h):
                _h(signal.SIGTERM, None)
        if self.silent:
            raise subprocess.TimeoutExpired(args, timeout or 10)
        verb = args[0]
        # `dark:<verb>`: once <verb> was asked, no inspect gets an answer
        # (should-fix batch).
        if verb == "inspect" and any(
                f"dark:{v}" in self.refuse and self.verbs(v)
                for v in ("rm", "rename")):
            raise subprocess.TimeoutExpired(args, timeout or 10)
        if verb == "inspect":
            rest, fmt, typed = args[1:], None, None
            if rest[:1] in (["--format"], ["-f"]):
                fmt, rest = rest[1], rest[2:]
            if rest[:1] == ["--type"]:
                typed, rest = rest[1], rest[2:]
            found = []
            for ref in rest:
                if (ref.endswith("_updater")
                        and self.helper_gone_after is not None):
                    self.helper_asked += 1
                    if self.helper_asked > self.helper_gone_after:
                        self.c.pop(ref, None)
                self.asked_of[ref] = self.asked_of.get(ref, 0) + 1
                if self.asked_of[ref] in self.dark_nth.get(ref, ()):
                    return CP(1, "", "Cannot connect to the Docker daemon at "
                                     "unix:///var/run/docker.sock\n")
                if self.dark_first.get(ref):
                    self.dark_first[ref] -= 1
                    return CP(1, "", "Cannot connect to the Docker daemon at "
                                     "unix:///var/run/docker.sock\n")
                if f"inspect:{ref}" in self.refuse:
                    return CP(1, "", "Cannot connect to the Docker daemon at "
                                     "unix:///var/run/docker.sock\n")
                name, c = self.find(ref)
                if c is None and typed is None and ref in self.images:
                    # An image answers: its fields are not a container's.
                    if fmt is None:
                        return CP(0, json.dumps([{"Id": "sha256:" + "ee" * 32,
                                                  "RepoTags": [ref]}]))
                    if "State" in fmt or "RestartCount" in fmt:
                        return CP(1, "", "template: can't evaluate field "
                                         "State in type image.InspectResponse\n")
                    return CP(0, "sha256:" + "ee" * 32 + "\n")
                if c is None:
                    return CP(1, "", ("Error: No such container: " if typed
                                      else "Error: No such object: ")
                              + f"{ref}\n")
                found.append((name, c))
            if fmt is None:
                _out = json.dumps([self._ins(n, c) for n, c in found])
                for _, c in found:
                    # Started, and dead again after that many looks (C4).
                    if c.get("dies_in"):
                        c["dies_in"] -= 1
                        if not c["dies_in"]:
                            c["running"] = False
                return CP(0, _out)
            if fmt == "{{.Id}}":
                return CP(0, "".join(c["Id"] + "\n" for _, c in found))
            if fmt == "{{.State.Running}}":
                return CP(0, "".join(
                    ("true" if c["running"] else "false") + "\n"
                    for _, c in found))
            if fmt == "{{.Name}}":
                return CP(0, "".join("/" + n + "\n" for n, _ in found))
            if STAY and fmt == STAY:
                if any(f"stay:{n}" in self.refuse for n, _ in found):
                    return CP(1, "", "error during connect: Get \"http://"
                              "docker.example.com/v1.54/containers/ds/json\""
                              ": EOF\n")
                return CP(0, "".join(self._stay(c) + "\n"
                                     for _, c in found))
            if fmt == "{{.Id}}|{{.Config.Hostname}}":
                return CP(0, "".join(f"{c['Id']}|{c['Id'][:12]}\n"
                                     for _, c in found))
            return CP(1, "", f"unsupported format {fmt}")
        if verb == "ps":
            return CP(0, "".join(c["Id"] + "\n" for c in self.c.values()
                                 if c["running"]))
        if verb == "update":
            if "silent:update" in self.refuse:
                raise subprocess.TimeoutExpired(args, timeout or 10)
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
        if verb == "rm" and "silent:rm" in self.refuse:
            raise subprocess.TimeoutExpired(args, timeout or 10)
        if verb == "rm" and "rm" not in self.refuse:
            name, c = self.find(args[-1])
            if c is None:
                return CP(1, "", f"Error: No such container: {args[-1]}\n")
            # The real CLI refuses a running container without -f
            # (measured 03.12.2026, Docker 29.5.3: "cannot remove
            # container …: container is running: stop the container
            # before removing or force remove", rc 1; Podman 4.9.3 rc 2);
            # a loop reads as running (F13).
            if c["running"] and "-f" not in args and "--force" not in args:
                return CP(1, "", f"Error response from daemon: cannot remove "
                          f"container \"{name}\": container is running: "
                          f"stop the container before removing or force "
                          f"remove\n")
            del self.c[name]
            # `lied:rm`: done, and still a non-zero exit with the
            # runtime's words about its clean-up (measured on Podman
            # 4.9.4 in the live repeat of 21.12.2026: the remove event
            # came, `ps -a` had no such container, rc 1).
            if "lied:rm" in self.refuse:
                return CP(1, "", f"Error: cleaning up container "
                          f"{c['Id']}: unmounting container {c['Id']}: "
                          f"device or resource busy\n")
            # `lost:<verb>`: done, but the answer never comes (should-fix
            # batch).
            if "lost:rm" in self.refuse:
                raise subprocess.TimeoutExpired(args, timeout or 10)
            return CP(0, args[-1] + "\n")
        if f"silent:{verb}" in self.refuse:
            raise subprocess.TimeoutExpired(args, timeout or 10)
        if verb == "start":
            name, c = self.find(args[-1])
            if c is None:
                return CP(1, "", f"Error: No such container: {args[-1]}\n")
            if "start" in self.refuse:
                return CP(1, "", "Error response from daemon: cannot start\n")
            c["running"] = True
            c["created"] = False
            if c.get("start_dies"):
                c["dies_in"] = c["start_dies"]
            return CP(0, args[-1] + "\n")
        if verb == "rename" and "rename" not in self.refuse:
            name, c = self.find(args[1])
            if c is None or args[2] in self.c:
                return CP(1, "", "Error response from daemon: rename\n")
            self.c[args[2]] = self.c.pop(name)
            if "lost:rename" in self.refuse:
                raise subprocess.TimeoutExpired(args, timeout or 10)
            return CP(0, "")
        if verb in ("rm", "rename", "kill", "start", "run", "restart"):
            return CP(1, "", f"the stand-in refuses {verb}\n")
        return CP(1, "", f"unknown verb {verb}\n")

    @staticmethod
    def _stay(c):
        """`selfupdate.STAY_FORMAT`. A loop as the daemons show it
        (measured 03.12.2026, Docker 29.5.3 and Podman 4.9.3): running,
        not restarting, with a new RestartCount and StartedAt after each
        crash — here after every look."""
        c["looks"] = c.get("looks", 0) + 1
        # Not started yet at the first looks, as at a boot where the
        # daemon starts `ds` after `ds_old` (should-fix batch).
        if c.get("up_after") and c["looks"] > c["up_after"]:
            c["running"] = True
        if c.get("restarting"):
            return "restarting 3 2026-12-03T00:00:00Z none"
        if not c["running"] and c.get("created"):
            # Created and never started (C7): what `docker create` leaves,
            # Docker's zero time (Podman writes it with spaces).
            return ("created 0 0001-01-01 00:00:00 +0000 UTC none"
                    if c.get("bare") else
                    "created 0 0001-01-01T00:00:00Z none")
        if not c["running"]:
            return "exited 0 2026-12-03T00:00:00Z none"
        if c.get("boot_fail"):
            # One failed start at a boot, then it stays: the first look
            # before the daemon's second try, the rest after it.
            return ("running 0 2026-12-03T00:00:00Z none" if c["looks"] == 1
                    else "running 1 2026-12-03T00:00:03Z none")
        if c.get("looping"):
            return (f"running {c['looks']} "
                    f"2026-12-03T00:00:{c['looks']:02d}.5Z none")
        _h = c.get('health', 'none')
        if isinstance(_h, (list, tuple)):
            # One word per look, the last one from then on (F15: a
            # healthcheck still `starting` before its first verdict).
            _h = _h[min(c["looks"], len(_h)) - 1]
        return f"running {c.get('restarts', 0)} 2026-12-03T00:00:00Z {_h}"

    @staticmethod
    def _ins(name, c):
        # A container the daemon starts after that many inspects (a boot
        # that starts `<n>` seconds after `<n>_old`, C7).
        if c.get("start_after_inspects"):
            c["start_after_inspects"] -= 1
            if not c["start_after_inspects"]:
                c["running"] = True
        return {"Id": c["Id"], "Name": "/" + name,
                # Top level, as Docker and Podman have it; 0 after every
                # daemon start (measured for the beta.3 plan).
                "RestartCount": c.get("restarts", 0),
                # The Podman CLI gives the image id bare, Docker's with
                # `sha256:` (measured, Podman 4.9.3 and Docker 29.5.3).
                "Image": ("" if c.get("bare") else "sha256:") + c["Id"],
                "State": dict(
                    {"Running": c["running"],
                     "Restarting": c.get("restarting", False),
                     # How its last run ended: 0 for one that ended on
                     # the stop signal itself, 137 for one the daemon
                     # killed when the stop's timeout ran out.
                     "ExitCode": c.get("exit", 0)},
                    # What `docker create` leaves (C7): created, and
                    # Docker's zero time (Podman writes it with spaces).
                    **({"Status": "created",
                        "StartedAt": ("0001-01-01 00:00:00 +0000 UTC"
                                      if c.get("bare") else
                                      "0001-01-01T00:00:00Z")}
                       if c.get("created") and not c["running"] else {})),
                "HostConfig": {"RestartPolicy": {"Name": c["policy"]}},
                # The Docker socket first, as every Docksentry container
                # has it; then the data mount (`tmpfs`: one with no
                # source), then whatever else the row gives it.
                "Mounts": ([{"Type": "bind",
                             "Source": "/var/run/docker.sock",
                             "Destination": "/var/run/docker.sock"}]
                           + ([{"Type": "tmpfs", "Source": "",
                                "Destination": c["data"]}]
                              if c.get("tmpfs") else
                              [] if c.get("source") is None else
                              [{"Type": "bind", "Source": c["source"],
                                "Destination": c["data"]}])
                           + list(c.get("mounts") or ())),
                "Config": {"Hostname": c["Id"][:12],
                           "Image": "ghcr.io/x/docksentry:latest",
                           "Labels": {"org.opencontainers.image.version":
                                      "9.9.9" if name == "ds" else "9.9.8"}}}

    def verbs(self, verb, name=None):
        return [a for a in self.calls
                if a[0] == verb and (name is None or a[-1] == name)]


#: (user, text) handed to `discord_bot.send_private`, full runs only.
PRIVATE = []
#: The SIGTERM handler when the start went on past the pair check.
TERM_AFTER = []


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
    skips = []

    def announce_urgent(self, text, skip=()):
        Bot.told.append(text)
        Bot.skips.append((text, tuple(skip or ())))

    def listen(self, *a, **k):
        return None


class Hosts(Fake):
    def __init__(self, *a, **k):
        self.local = Fake()
        self.is_multi = False
        self.names = ["local"]


def containers(me, sibling=None, sibling_running=True, sibling_restarting=False,
               sibling_source=SOURCE, helper=False, data=None,
               my_source=SOURCE, sibling_looping=False, sibling_health=None,
               sibling_up_after=0, my_looping=False, my_policy="always",
               my_health=None, sibling_boot_fail=False, my_restarts=0,
               sibling_policy="always", sibling_start_dies=0):
    """`me` is "ds" or "ds_old"; the sibling is the other one. A source
    of None is a data directory that is no mount."""
    other = "ds_old" if me == "ds" else "ds"
    out = {me: {"Id": NEW_ID if me == "ds" else OLD_ID, "running": True,
                "policy": my_policy, "data": data, "source": my_source,
                "looping": my_looping, "health": my_health or "none",
                "restarts": my_restarts}}
    if sibling:
        out[other] = {"Id": OLD_ID if me == "ds" else NEW_ID,
                      "running": sibling_running,
                      "restarting": sibling_restarting,
                      "looping": sibling_looping,
                      "boot_fail": sibling_boot_fail,
                      "health": sibling_health or "none",
                      "up_after": sibling_up_after,
                      "policy": sibling_policy, "data": data,
                      "start_dies": sibling_start_dies,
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
        Bot.skips = []
        PRIVATE.clear()
        put(_main, "TelegramBot", Bot)
        put(discord_bot, "send_private",
            lambda config, user, text, log=print: PRIVATE.append(
                (user, text)) or True)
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
            # The SIGTERM handler the pair check left for the rest of
            # the start.
            TERM_AFTER.append(signal.getsignal(signal.SIGTERM))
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
    # `dir`: a data directory of the caller's, kept after the start, for
    # a start that must see what the one before it left (F15).
    keep_dir = kw.pop("dir", None)
    data = keep_dir or tempfile.mkdtemp(prefix="f11_")
    during_watch = kw.pop("during_watch", None)
    # `term_when_set`: a stop that comes the moment the handler of that
    # name is set — before anything after it runs (F15: the take-back's
    # handler before its remove, which no daemon call reaches).
    term_when_set = kw.pop("term_when_set", None)
    refuse = kw.pop("refuse", ())
    silent = kw.pop("silent", False)
    on_stop = kw.pop("on_stop", None)
    bare = kw.pop("podman", False)
    term_on = kw.pop("term_on", None)
    images = kw.pop("images", ())
    dark_first = kw.pop("dark_first", None)
    helper_gone_after = kw.pop("helper_gone_after", None)
    dark_nth = kw.pop("dark_nth", None)
    # `cs`: the containers as the caller lays them out (C7), a dict or a
    # function of the data directory; else `containers(me, ...)`.
    cs = kw.pop("cs", None)
    daemon = Daemon((cs(data) if callable(cs) else cs) if cs is not None
                    else containers(me, data=data, **kw), silent=silent,
                    refuse=refuse, dark_first=dark_first, dark_nth=dark_nth,
                    helper_gone_after=helper_gone_after,
                    on_stop=(lambda n: on_stop(data, n)) if on_stop else None,
                    term_on=term_on, images=images,
                    during_watch=(lambda: during_watch(data))
                    if during_watch else None)
    for _c in daemon.c.values():
        _c["bare"] = bare
    for _p in (prep if isinstance(prep, (tuple, list)) else (prep,)):
        if _p:
            _p(data)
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
    TERM_AFTER.clear()
    # A handler that ends the process ends the start here instead: as
    # SystemExit, which nothing on the way catches as an error.
    _real_exit = os._exit

    def _exit(code):
        raise SystemExit(code)
    if term_on or term_when_set:
        os._exit = _exit
    _real_signal = single_instance.signal
    if term_when_set:
        def _set(sig, h):
            before = _real_signal.signal(sig, h)
            if (sig == _real_signal.SIGTERM and callable(h)
                    and getattr(h, "__name__", "") == term_when_set):
                h(sig, None)
            return before
        single_instance.signal = types.SimpleNamespace(
            **{k: getattr(_real_signal, k) for k in dir(_real_signal)
               if not k.startswith("__")})
        single_instance.signal.signal = _set
    try:
        with patched(daemon, full), contextlib.redirect_stdout(buf):
            try:
                _main.main()
                res["reached"] = True
            except SystemExit as e:
                res["exit"] = e.code
            except Reached:
                res["reached"] = True
            except Killed:
                res["killed"] = True
    except Exception as e:                                  # noqa: BLE001
        res["error"] = f"{type(e).__name__}: {e}"
    finally:
        os._exit = _real_exit
        single_instance.signal = _real_signal
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    res["out"] = buf.getvalue()
    res["before"] = before
    res["data"] = set(os.listdir(data))
    res["told"] = list(Bot.told) if full else []
    res["skips"] = list(Bot.skips) if full else []
    res["private"] = list(PRIVATE) if full else []
    res["term_after"] = list(TERM_AFTER)
    try:
        with open(os.path.join(data, "update_history.json"),
                  encoding="utf-8") as f:
            res["history"] = json.load(f)
    except (OSError, ValueError):
        res["history"] = None
    try:
        with open(os.path.join(data, WATCH_REPLY), encoding="utf-8") as f:
            res["watch_reply"] = json.load(f)
    except (OSError, ValueError):
        res["watch_reply"] = None
    try:
        with open(os.path.join(data, NOTE), encoding="utf-8") as f:
            res["note"] = json.load(f)
    except (OSError, ValueError):
        res["note"] = None
    try:
        with open(os.path.join(data, "selfupdate_refused.json"),
                  encoding="utf-8") as f:
            res["refused"] = json.load(f)
    except (OSError, ValueError):
        res["refused"] = None
    if not keep_dir:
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


def cut_log(cid=None, tail="", head="", age=0, h0=None):
    """The helper log a reboot cut off: `docker stop` said the name, the
    watch line, then `docker run -d` the new container's id (measured,
    Docker 29.5.3 and Podman 4.9.3: the full 64 hex on a line), then
    nothing. `tail` is what came after, for a watch that ended; `head`
    what `docker run -d` wrote before the id (its stderr goes into the
    same log). `h0`: the old container's health before the stop, on the
    line a helper since F16 writes after the watch line; None is the log
    of an older helper, without it."""
    def prep(data):
        _h0 = "" if h0 is None else f"{H0} {h0}\n"
        with open(os.path.join(data, LOG), "w", encoding="utf-8") as f:
            f.write(f"ds\n{WATCH}\n{_h0}{head}{cid or NEW_ID}\n{tail}")
        if age:
            _t = time.time() - age
            os.utime(os.path.join(data, LOG), (_t, _t))
    return prep


def asked(reply_to, fresh=True):
    """The self-update marker, with who asked."""
    def prep(data):
        with open(os.path.join(data, "selfupdate_restart.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"image": "ghcr.io/x/docksentry:latest",
                       "ts": time.time() - (0 if fresh else 7200),
                       "reply_to": reply_to}, f)
    return prep


def watch_reply(cid, reply_to):
    def prep(data):
        with open(os.path.join(data, WATCH_REPLY), "w",
                  encoding="utf-8") as f:
            json.dump({"id": cid, "reply_to": reply_to}, f)
    return prep


def history(*details):
    def prep(data):
        with open(os.path.join(data, "update_history.json"), "w",
                  encoding="utf-8") as f:
            json.dump([{"timestamp": "2026-12-01 10:00:00", "container": "ds",
                        "image": "ghcr.io/x/docksentry:latest",
                        "success": True, "detail": d} for d in details], f)
    return prep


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


# F12: …and that handler ends the process. Run here with `os._exit`
# stood in, so the check sees the exit instead of being ended by it.
class _Exited(Exception):
    pass


def _ends(handler):
    real = os._exit

    def fake(code):
        raise _Exited(code)
    os._exit = fake
    try:
        handler(signal.SIGTERM, None)
    except _Exited as e:
        return e.args[0]
    except Exception:                                       # noqa: BLE001
        return None
    finally:
        os._exit = real
    return None


checks["F12: …and that handler ends the process, with code 0"] = (
    callable(r["daemon"].term_at_stop)
    and _ends(r["daemon"].term_at_stop) == 0)

# counter-directions on the ds_old side
r = start("ds_old", sibling=True, helper=True)
# Was a normal start beside `ds`: a daemon restart under live-restore
# starts `ds_old` on its lent `always` while the helper and `ds` run on,
# and both ran until the helper ended (review of 70fa060, measured).
checks["ds_old beside a running ds with a helper still watching: the daemon "
       "stops it by name, its policy and ds untouched, no note"] = (
    not r["reached"] and r["exit"] == 0
    and r["daemon"].verbs("stop", "ds_old") and not r["daemon"].verbs("update")
    and not acted(r, "ds") and r["note"] is None)
r = start("ds_old", sibling=True, sibling_running=False, helper=True)
checks["ds_old beside a stopped ds with a helper still watching: normal "
       "start, nothing touched"] = (
    r["reached"] and r["exit"] is None and not acted(r, "ds_old")
    and not acted(r, "ds") and r["note"] is None)
r = start("ds_old", sibling=False)
checks["ds_old without a ds: normal start, nothing touched"] = (
    r["reached"] and not acted(r, "ds_old") and r["note"] is None)
r = start("ds_old", sibling=True, sibling_running=False)
checks["ds_old beside a stopped ds: normal start, nothing touched"] = (
    r["reached"] and not acted(r, "ds_old") and not acted(r, "ds")
    and not r["daemon"].verbs("rm") and not r["daemon"].verbs("rename"))
checks["F13: …not even watched without proof of a cut-off watch"] = (
    "stay" not in r["daemon"].term_at
    and "Single-instance check" not in r["out"])

# ── I am ds_old, ds does not stay up: I take its place (F12) ────────
# One look was not enough: a loop reads as running, not restarting, at
# most looks (measured), and ds_old stepped down beside a ds that died
# again. Now ds_old watches ds; a ds that does not stay up is removed
# (its image stays) and ds_old takes the name — since F13 only with
# proof that a self-update watch of this very ds was cut off: the
# helper log's watch line, the id `docker run -d` wrote under it, no
# verdict after it (`cut_log`).
def took_back(r):
    d = r["daemon"]
    return (r["exit"] is None and r["reached"] and "ds" in d.c
            and d.c["ds"]["Id"] == OLD_ID and "ds_old" not in d.c
            and bool(d.verbs("rm", "ds")))


for _how, _kw in (
        ("in a restart loop as the daemons show it (running, a new "
         "RestartCount after each crash)", {"sibling_looping": True}),
        ("restarting at the first look", {"sibling_restarting": True}),
        ("running with an unhealthy healthcheck",
         {"sibling_health": "unhealthy"})):
    r = start("ds_old", sibling=True, prep=cut_log(), **_kw)
    checks[f"F12: ds_old beside a ds {_how}: does not step down — ds goes, "
           f"ds_old takes its name and starts normally"] = took_back(r)
    checks[f"F12: …({_how}) its own restart policy untouched, no note"] = (
        safe(lambda: r["daemon"].c["ds"]["policy"] == "always")
        and r["note"] is None)
# C3: a ds that failed once at a boot and then stays is not taken back
# (one rise of the count is forgiven where the proof of a cut-off watch
# is held); a second failure is.
r = start("ds_old", sibling=True, sibling_boot_fail=True, prep=cut_log())
checks["C3: ds_old beside a ds that failed once at its start and then "
       "stays up: no take-back"] = (
    not took_back(r) and r["error"] is None
    and safe(lambda: r["daemon"].c["ds"]["Id"] == NEW_ID))
r = start("ds_old", sibling=True, sibling_boot_fail=True)
checks["C3, other way: without the proof the same ds is not judged "
       "(nothing to take back)"] = (
    not took_back(r) and r["error"] is None)
r = start("ds_old", sibling=True, sibling_looping=True, prep=cut_log())
checks["F12: …and the image ds ran is left out of the automatic "
       "self-update, as after the helper's rollback"] = (
    "selfupdate_refused.json" in r["data"])
checks["F12 review: …kept as the automatic self-update compares it "
       "(sha256:…)"] = (r["refused"] or {}).get("image_id") == (
    "sha256:" + NEW_ID)
# The Podman CLI gives the image id bare. `remember_refused` took only
# `sha256:…` and wrote nothing, and the automatic self-update took the
# failing image again on its next tick (review of 1391caf, measured with
# `podman create busybox` and Podman 4.9.3).
r = start("ds_old", sibling=True, sibling_looping=True, podman=True,
          prep=cut_log())
checks["F12 review: …with the Podman CLI's bare image id too, kept as "
       "sha256:…"] = (
    took_back(r) and (r["refused"] or {}).get("image_id") == (
        "sha256:" + NEW_ID))
r = start("ds_old", sibling=True, sibling_looping=True, full=True,
          prep=cut_log())
checks["F12: …and the start says it went back, with no hard kill"] = (
    r["error"] is None
    and EN0("pair_rolled_back", name="ds", new="v9.9.9", old="v1")
    != "pair_rolled_back" and any(
        EN0("pair_rolled_back", name="ds", new="v9.9.9",
            old=f"v{_version.VERSION}") in m for m in r["told"])
    and not any(EN0("startup_hard_kill") in m for m in r["told"]))
# The rename after the remove, refused or not answered: no container is
# called ds then, and the start said "runs as `ds` again" (review of
# 1391caf). It says the rename was not confirmed and names ds_old.
_unren = EN0("pair_rolled_back_unrenamed", name="ds", running="ds_old",
             new="v9.9.9", old=f"v{_version.VERSION}")
for _how, _ref in (("refuses", {"rename"}),
                   ("does not answer", {"silent:rename"})):
    r = start("ds_old", sibling=True, sibling_looping=True, refuse=_ref,
              full=True, prep=cut_log())
    checks[f"F12 review: a rename the daemon {_how} after the remove: the "
           f"start does not say it runs as ds again, it names ds_old"] = (
        r["error"] is None and r["exit"] is None and "ds" not in r["daemon"].c
        and _unren != "pair_rolled_back_unrenamed"
        and any(_unren in m for m in r["told"])
        and not any(EN0("pair_rolled_back", name="ds", new="v9.9.9",
                        old=f"v{_version.VERSION}") in m for m in r["told"]))
    checks[f"F12 review: …({_how}) the image is still left out"] = (
        (r["refused"] or {}).get("image_id") == "sha256:" + NEW_ID)
r = start("ds_old", sibling=True, sibling_looping=True, refuse={"rm"},
          prep=cut_log())
checks["F12: …a remove the daemon refuses leaves both as they are: normal "
       "start as ds_old"] = (
    r["exit"] is None and r["reached"] and "ds" in r["daemon"].c
    and "ds_old" in r["daemon"].c and not r["daemon"].verbs("rename"))
r = start("ds_old", sibling=True, refuse={"stay:ds"}, prep=cut_log())
checks["F12: ds_old where the daemon does not say whether ds stays up: "
       "normal start, nothing touched, one log line that says so"] = (
    r["exit"] is None and r["reached"] and not acted(r, "ds_old")
    and not r["daemon"].verbs("rm") and not r["daemon"].verbs("rename")
    and sum("Single-instance check" in ln
            for ln in r["out"].splitlines()) == 1
    and "did not answer" in r["out"] and "nothing shows" not in r["out"])
r = start("ds_old", sibling=True, sibling_health="healthy")
checks["F13: ds_old beside a ds whose healthcheck says healthy steps down "
       "only after watching it more than once — healthy ends no watch"] = (
    r["exit"] == 0 and not r["daemon"].verbs("rm")
    and r["daemon"].c["ds"].get("looks", 0) > 1)
r = start("ds_old", sibling=True)
checks["F12, other way: ds_old beside a ds that stays up still steps down, "
       "having watched it more than once"] = (
    r["exit"] == 0 and not r["daemon"].verbs("rm")
    and r["daemon"].c["ds"].get("looks", 0) > 1)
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
# The pair thread asks again who I am (it runs in place here, and gives
# up after its bound with a line of its own).
checks["…and says so in one log line"] = (
    sum("Single-instance check" in ln and "gave up asking" not in ln
        for ln in r["out"].splitlines()) == 1
    and "did not answer" in r["out"])
checks["…the thread that asks again gives up after its bound, nothing "
       "touched"] = (
    sum("gave up asking which container I am" in ln
        for ln in r["out"].splitlines()) == 1
    and not acted(r, "ds_old") and not acted(r, "ds"))

# ── F13: going back only on proof of a cut-off watch of this ds ─────
# The take-back ran on any ds_old beside a ds that failed the watch, with
# nothing tying it to a self-update: a ds_old kept (Podman keeps its
# policy) came up at a later boot, a good ds restarted once in the 30 s,
# and ds_old removed it, refused its image for the automatic self-update
# and marked a weeks-old history row as rolled back (delta audit over
# F12). Without proof: F11 — no step-down beside a ds that does not stay
# up, nothing touched, one log line.
OLD_ROW = "🗓️ a → b (selfupdate v2.20.0 → v3.0.0-beta.1)"
CUR_ROW = f"🗓️ a → b (selfupdate v{_version.VERSION} → ?)"


def untouched_beside(r):
    d = r["daemon"]
    return (r["exit"] is None and r["reached"] and r["error"] is None
            and "ds" in d.c and d.c["ds"]["Id"] == NEW_ID and "ds_old" in d.c
            and not d.verbs("rm") and not d.verbs("rename")
            and not acted(r, "ds_old") and r["refused"] is None)


r = start("ds_old", sibling=True, sibling_restarting=True)
checks["F13: ds_old beside a ds restarting at the first look, no proof: "
       "watched, not up, nothing touched, said in the log"] = (
    untouched_beside(r) and "did not stay up (restarted)" in r["out"]
    and "cut off" in r["out"])
for _how, _prep in (
        ("no helper log at all", None),
        ("a helper log naming another container", cut_log(cid="12" * 32)),
        ("a helper log whose watch kept the new version",
         cut_log(tail=selfupdate.HELPER_KEPT_LINE + "\n")),
        ("a helper log whose watch already decided",
         cut_log(tail=selfupdate.HELPER_NOT_UP_LINE + " (exited) — "
                 "reverting to the previous one\n")),
        # Each verdict ends the watch, the daemon's silence and a failed
        # recreate too (delta audit over F13: only the two above were
        # checked).
        ("a helper log whose daemon did not answer the watch",
         cut_log(tail=selfupdate.HELPER_NOANSWER_LINE + " — reverting to "
                 "the previous one\n")),
        ("a helper log whose recreate failed",
         cut_log(tail="Selfupdate recreate failed — rolling back\n"))):
    r = start("ds_old", sibling=True, sibling_looping=True,
              prep=(_prep, history(OLD_ROW)))
    checks[f"F13: ds_old beside a looping ds, {_how}: no take-back — ds "
           f"stays, no refused image, ds_old starts normally"] = (
        untouched_beside(r))
    checks[f"F13: …({_how}) the history is untouched"] = safe(
        lambda: r["history"][-1]["success"] is True
        and r["history"][-1]["detail"] == OLD_ROW)
    checks[f"F13: …({_how}) and one log line says why"] = (
        sum("Single-instance check" in ln
            for ln in r["out"].splitlines()) == 1
        and "cut off" in r["out"])
# With proof, a ds that is not running at the first look is part of the
# watch, too (Podman: one look in 80 read `stopped` in a loop, measured).
r = start("ds_old", sibling=True, sibling_running=False, prep=cut_log())
checks["F13: with proof, a ds that stays stopped does not stay up: "
       "ds goes, ds_old takes its name"] = took_back(r)
checks["F13: …and the helper log that proved it is gone (one proof, one "
       "take-back)"] = LOG not in r["data"]
# At a boot both come back at about the same time, and `ds_old` may look
# before the daemon has started `ds`: `podman start --all` goes in the
# order the containers were made (measured 03.12.2026, Podman 4.9.3, six
# busybox, about 90 ms apart), and `ds` is the newest. A `ds` not started
# yet was taken back at the first look, unjudged, its image refused
# (review of e458cf2). It gets time to come up now.
r = start("ds_old", sibling=True, sibling_running=False, sibling_up_after=3,
          prep=cut_log())
checks["should-fix: with proof, a ds that comes up a few looks late and "
       "stays up is not taken back: ds_old steps down"] = (
    r["exit"] == 0 and "ds" in r["daemon"].c
    and r["daemon"].c["ds"]["Id"] == NEW_ID
    and not r["daemon"].verbs("rm") and not r["daemon"].verbs("rename"))
checks["should-fix: …and no image refused for it"] = (
    "selfupdate_refused.json" not in r["data"])
r = start("ds_old", sibling=True, sibling_running=False, sibling_up_after=3,
          sibling_looping=True, prep=cut_log())
checks["should-fix: …but one that comes up late and loops is taken back"] = (
    took_back(r))
# `docker run -d` writes its stderr into the helper log too (`2>&1`), and
# lines come before the id: Docker 29.5.3 with `--network host -p
# 18999:80` wrote "WARNING: Published ports are discarded when using host
# network mode", and an image not there yet its pull lines. The helper
# runs the docker CLI, against Podman's socket too: there it wrote no
# warning, and its pull lines Docker-style ("Unable to find image …
# locally", "<12 hex>: Pulling fs layer"); the Podman CLI's own "Port
# mappings have been discarded …" and "Trying to pull …" never reach this
# log (measured 03.12.2026, Docker 29.5.3 and Podman 4.9.3; the delta
# audit over F13 found the earlier stand-ins here written in the Podman
# CLI's words). The proof only took the first line and never found the
# id under a warning (review of e458cf2).
_DOCKER_WARN = ("WARNING: Published ports are discarded when using host "
                "network mode\n")
_DOCKER_PULL = (
    "Unable to find image 'ghcr.io/x/docksentry:latest' locally\n"
    "latest: Pulling from x/docksentry\n"
    "381fec8d55d0: Pulling fs layer\n"
    "381fec8d55d0: Download complete\n"
    "381fec8d55d0: Pull complete\n"
    "Digest: sha256:" + "4f" * 32 + "\n"
    "Status: Downloaded newer image for ghcr.io/x/docksentry:latest\n")
_PODMAN_PULL = (
    "Unable to find image 'ghcr.io/x/docksentry:latest' locally\n"
    "381fec8d55d0: Pulling fs layer\n"
    "381fec8d55d0: Download complete\n"
    "692ece1a4048: Pulling fs layer\n"
    "692ece1a4048: Download complete\n")
for _how, _head in (("Docker's warning", _DOCKER_WARN),
                    ("Docker's pull lines", _DOCKER_PULL),
                    ("the pull lines through Podman's socket",
                     _PODMAN_PULL)):
    r = start("ds_old", sibling=True, sibling_looping=True,
              prep=cut_log(head=_head))
    checks[f"should-fix: the proof is found under {_how} before the id: "
           f"ds goes, ds_old takes its name"] = took_back(r)
_d = tempfile.mkdtemp(prefix="f13w_")
cut_log(head=_DOCKER_WARN + _PODMAN_PULL)(_d)
checks["should-fix: cut_off_watch reads the id under warning lines"] = (
    selfupdate.cut_off_watch(types.SimpleNamespace(
        selfupdate_helper_log=os.path.join(_d, LOG))) == NEW_ID)
cut_log(head=_DOCKER_WARN, cid="not-an-id")(_d)
checks["should-fix: …and still nothing when no line is an id"] = (
    selfupdate.cut_off_watch(types.SimpleNamespace(
        selfupdate_helper_log=os.path.join(_d, LOG))) == "")
# Without proof, a stopped ds stays as it is (above: "ds_old beside a
# stopped ds"). The proof goes with whatever settles the pair:
r = start("ds_old", sibling=True, prep=cut_log())
checks["F13: a ds_old that steps down beside a ds that stays up takes the "
       "proof with it"] = r["exit"] == 0 and LOG not in r["data"]
r = start("ds", sibling=True, prep=cut_log())
checks["F13: …and so does a ds that stops a running ds_old"] = (
    r["reached"] and bool(r["daemon"].verbs("stop", "ds_old"))
    and LOG not in r["data"])
r = start("ds", sibling=False, helper=True, prep=cut_log())
checks["F13, other way: a ds alone leaves the helper log to its own start "
       "while the helper watches"] = (r["reached"] and LOG in r["data"])
# …and the history: only the row of this self-update, from the version
# that runs here to ds's.
r = start("ds_old", sibling=True, sibling_looping=True,
          prep=(cut_log(), history(OLD_ROW, CUR_ROW)))
checks["F13: the take-back marks only this self-update's history row "
       "rolled back"] = took_back(r) and safe(
    lambda: [h["success"] for h in r["history"]] == [True, False]
    and r["history"][0]["detail"] == OLD_ROW
    and r["history"][1]["detail"].endswith("→ v9.9.9) — rolled back")
    and f"selfupdate v{_version.VERSION} →" in r["history"][1]["detail"])
r = start("ds_old", sibling=True, sibling_looping=True,
          prep=(cut_log(), history(CUR_ROW, OLD_ROW)))
checks["F13: …and none when the newest self-update row is another "
       "version's"] = took_back(r) and safe(
    lambda: [h["success"] for h in r["history"]] == [True, True])
r = start("ds_old", sibling=True, sibling_looping=True,
          prep=(cut_log(), history(CUR_ROW, "🗓️ a → b (selfupdate v2.20.0 → ?)")))
checks["F13: …nor when the newest one, still open, is from another "
       "version"] = took_back(r) and safe(
    lambda: [h["success"] for h in r["history"]] == [True, True])
r = start("ds_old", sibling=True, sibling_looping=True,
          prep=(cut_log(), history(
              f"🗓️ a → b (selfupdate v{_version.VERSION} → v1.2.3)")))
checks["F13: …nor when it went to a version other than ds's"] = (
    took_back(r) and safe(lambda: r["history"][-1]["success"] is True))

# SIGTERM while ds_old watches ds: ds's own start stops ds_old then. As
# PID 1 without a handler it ignored that stop until its watch was over
# (up to 30 s), and its step-down note came after ds had read the notes
# (delta audit over F12).
r = start("ds_old", sibling=True, sibling_looping=True, prep=cut_log())
_h = r["daemon"].term_at.get("stay")
checks["F13: while ds_old watches ds, SIGTERM ends it, with code 0"] = (
    callable(_h) and _ends(_h) == 0)
# The handler went back to the default right after the watch, and a
# stop from ds's next life that came during the take-back was ignored:
# ds_old took the name ds with the restart policy `no` ds had just given
# it (delta audit over F13). It is heard through the take-back now.
checks["F14: …and through the take-back a stop is still heard: the remove "
       "and the rename see a handler"] = (
    callable(r["daemon"].term_at.get("rm"))
    and callable(r["daemon"].term_at.get("rename"))
    and bool(r["daemon"].verbs("rm")))
checks["F14: …and once the pair check is over the handler is the one from "
       "before (the start sets its own later)"] = (
    r["reached"] and r["term_after"] == [signal.SIG_DFL])


def old_notes_while_stopped(data, name):
    """ds_old's watch ended just as ds's stop came: its note lands
    after ds has read the notes."""
    if name == "ds_old":
        with open(os.path.join(data, NOTE), "w", encoding="utf-8") as f:
            json.dump({"name": "ds", "old": "ds_old", "restart_off": True,
                       "ts": time.time()}, f)


r = start("ds", sibling=True, on_stop=old_notes_while_stopped)
checks["F13: a step-down note ds_old leaves during ds's stop of it does "
       "not outlive that start"] = r["reached"] and NOTE not in r["data"]

# What the take-back says, and to whom.
_REASON = f"{selfupdate.HELPER_NOT_UP_LINE} (restarted)"
r = start("ds_old", sibling=True, sibling_looping=True, full=True,
          prep=cut_log())
_tb = [m for m in r["told"] if EN0("pair_rolled_back", name="ds",
                                     new="v9.9.9",
                                     old=f"v{_version.VERSION}") in m]
checks["F13: the take-back names why the new version did not stay up"] = (
    bool(_tb) and _REASON in _tb[0])
checks["F13: …and that the automatic self-update leaves that image out"] = (
    bool(_tb) and EN0("selfupdate_not_alive_skip") in _tb[0])
checks["F13: …and goes to every channel when nobody asked in private"] = (
    bool(_tb) and any(m == _tb[0] and sk == () for m, sk in r["skips"])
    and not r["private"])
_who = {"discord_user": "4242"}
from notifier import DISCORD_CHANNELS  # noqa: E402
for _how, _prep in (
        ("the self-update marker the new version never read",
         asked(_who)),
        ("what the new version's start kept of it",
         watch_reply(NEW_ID, _who))):
    r = start("ds_old", sibling=True, sibling_looping=True, full=True,
              prep=(cut_log(), _prep))
    _tb = [(m, sk) for m, sk in r["skips"] if EN0(
        "pair_rolled_back", name="ds", new="v9.9.9",
        old=f"v{_version.VERSION}") in m]
    checks[f"F13: a private /selfupdate's take-back stays out of the Discord "
           f"channels ({_how})"] = (
        bool(_tb) and all(set(DISCORD_CHANNELS) <= set(sk) for _, sk in _tb))
    checks[f"F13: …and goes to who asked ({_how})"] = (
        bool(_tb) and any(u == "4242" and _tb[0][0] in t
                          for u, t in r["private"]))
r = start("ds_old", sibling=True, sibling_looping=True, full=True,
          prep=(cut_log(), watch_reply("12" * 32, _who)))
checks["F13, other way: what a start kept for another container does not "
       "make it private"] = not r["private"] and any(
    sk == () for m, sk in r["skips"] if "Self-update rolled back" in m)
# The new version's start, inside the watch, keeps who asked: it reads
# (and removes) the marker, and the take-back would not know otherwise.
r = start("ds", sibling=False, helper=True, full=True,
          prep=(cut_log(), asked(_who)))
checks["F13: a start inside the watch keeps who asked, for the id the "
       "helper is watching"] = (r["watch_reply"] or {}) == {
    "id": NEW_ID, "reply_to": _who}
r = start("ds", sibling=False, full=True, prep=(asked(_who),
                                               watch_reply(NEW_ID, _who)))
checks["F13, other way: outside a watch it keeps nothing, and drops what "
       "an earlier one kept"] = r["watch_reply"] is None and r["error"] is None

# A remove the daemon refuses at the take-back leaves two Docksentry on
# one data directory. Only stdout said so (delta audit over F12).
r = start("ds_old", sibling=True, sibling_looping=True, refuse={"rm"},
          full=True, prep=cut_log())
_refd = EN0("pair_take_back_refused", name="ds", old="ds_old", new="v9.9.9")
checks["F13: a take-back whose remove the daemon refuses is said on the "
       "channels"] = (
    _refd != "pair_take_back_refused" and any(_refd in m for m in r["told"]))

# The deferred pass's marker stays through the wait for the helper since
# F12 (up to 17 minutes), and for good if the process ends in it. Its
# mere presence made the next start a "self-update restart": no startup
# line, no storage or data-loss alert (delta audit over F12).
def deferred(data):
    with open(os.path.join(data, "deferred_check.json"), "w",
              encoding="utf-8") as f:
        json.dump({"trigger_time": time.strftime("%Y-%m-%dT%H:%M:%S"),
                   "reason": "post-selfupdate"}, f)


_started = EN0("startup_message", version=_version.VERSION)
r = start("ds", sibling=False, full=True, prep=deferred)
checks["F13: a deferred-check marker a cut-off wait left behind does not "
       "make a later start a self-update restart: the startup line comes"] = (
    r["error"] is None and any(_started in m for m in r["told"]))
r = start("ds", sibling=False, full=True, prep=(deferred, asked(None)))
checks["F13, other way: the start a self-update brought (its marker fresh) "
       "leaves the startup line to the resumed pass"] = (
    r["error"] is None and r["reached"] and "Docksentry started." in r["out"]
    and not any(_started in m for m in r["told"]))

# ── "stays up" is the whole window (F13) ───────────────────────────
# `stays_up` took the first `healthy` as up, and nothing checked that it
# watches for ALIVE_SECONDS: a watch cut to two looks stayed green
# (delta audit over F12). Driven here with a clock of its own: the
# stand-in container lives `life` seconds of that clock, then restarts —
# a new RestartCount and StartedAt, `running` at every look, as the
# daemons show a loop (measured 03.12.2026). `podman` gives StartedAt the
# way the Podman CLI writes it, with spaces.
class Life:
    def __init__(self, life=None, health="none", podman=False, down=0,
                 down_as="exited"):
        self.t, self.life, self.health, self.podman = 0.0, life, health, podman
        self.looks = 0
        # Not started for the first `down` seconds, read as `down_as`.
        self.down, self.down_as = down, down_as

    def clock(self):
        return self.t

    def sleep(self, s):
        self.t += s

    def run(self, args, timeout=None, **kw):
        self.looks += 1
        if self.t < self.down:
            return CP(0, f"{self.down_as} 0 0001-01-01T00:00:00Z none\n")
        n = int((self.t - self.down) // self.life) if self.life else 0
        at = self.down + n * (self.life or 0)
        started = (f"2026-12-03 10:00:{at:06.3f} +0100 CET" if self.podman
                   else f"2026-12-03T09:00:{at:06.3f}Z")
        return CP(0, f"running {n} {started} {self.health}\n")


def stays(come_up=None, unhealthy_ok=False, **kw):
    life = Life(**kw)
    more = {} if come_up is None else {"come_up": come_up}
    if unhealthy_ok:
        more["unhealthy_ok"] = True
    try:
        up, why = selfupdate.stays_up(life.run, "ds", clock=life.clock,
                                      sleep=life.sleep, **more)
    except Exception as e:                                  # noqa: BLE001
        return None, f"{type(e).__name__}: {e}", life
    return up, why, life


_secs = selfupdate.ALIVE_SECONDS
for _podman in (False, True):
    _how = "Podman CLI's StartedAt" if _podman else "Docker's StartedAt"
    _up, _why, _l = stays(podman=_podman)
    checks[f"F13 ({_how}): a ds that runs on is up only after the whole "
           f"window, {_secs} s of looks"] = (
        _up is True and _l.t >= _secs and _l.looks > 2)
    _up, _why, _l = stays(health="healthy", podman=_podman)
    checks[f"F13 ({_how}): …healthy too: no up before the window's end"] = (
        _up is True and _l.t >= _secs)
    for _life in (3, _secs - 5):
        _up, _why, _l = stays(life=_life, podman=_podman)
        checks[f"F13 ({_how}): a ds that lives {_life} s and restarts is not "
               f"up (restarted)"] = (_up is False and _why == "restarted")
    _up, _why, _l = stays(life=_secs - 5, health="healthy", podman=_podman)
    checks[f"F13 ({_how}): …nor one whose healthcheck says healthy in "
           f"every life"] = (_up is False and _why == "restarted")
    _up, _why, _l = stays(health="unhealthy", podman=_podman)
    checks[f"F13 ({_how}): an unhealthy ds is not up"] = (
        _up is False and _why == "unhealthy")
    # C9: with `unhealthy_ok` (the old one was still starting before the
    # stop) unhealthy is up; a death or restart is still not.
    _up, _why, _l = stays(health="unhealthy", podman=_podman,
                          unhealthy_ok=True)
    checks[f"C9 ({_how}): …with the old one still starting before the "
           f"stop, unhealthy is up"] = (_up is True and _why == "")
    _up, _why, _l = stays(life=_secs - 5, podman=_podman,
                          unhealthy_ok=True)
    checks[f"C9 ({_how}): …but a ds that restarts is still not up"] = (
        _up is False and _why == "restarted")
    # Time to come up (should-fix batch): a ds the daemon starts late is
    # watched for the whole window from its first `running` look.
    _wait = getattr(selfupdate, "COME_UP_SECONDS", 0)
    for _as in ("exited", "created"):
        _up, _why, _l = stays(come_up=_wait, down=10, down_as=_as,
                              podman=_podman)
        checks[f"should-fix ({_how}): a ds still {_as} for 10 s that then "
               f"runs on is up, after a whole window from its start"] = (
            _up is True and _l.t >= 10 + _secs)
    _up, _why, _l = stays(come_up=_wait, down=10, life=3, podman=_podman)
    checks[f"should-fix ({_how}): …one that comes up late and restarts "
           f"after 3 s is not up (restarted)"] = (
        _up is False and _why == "restarted")
    _up, _why, _l = stays(come_up=_wait, down=10 ** 6, podman=_podman)
    checks[f"should-fix ({_how}): …one that never comes up is not up "
           f"(exited), once the time to come up is over"] = (
        _up is False and _why == "exited" and _wait > 0 and _l.t >= _wait
        and _l.t < _wait + 2 * _secs)
    _up, _why, _l = stays(come_up=_wait, down=10, down_as="restarting",
                          podman=_podman)
    checks[f"should-fix ({_how}): …a ds restarting at the first look gets "
           f"no time: it crashed already (restarted)"] = (
        _up is False and _why == "restarted" and _l.looks == 1)
    _up, _why, _l = stays(down=10, podman=_podman)
    checks[f"should-fix ({_how}): without that time, a ds not running at "
           f"the first look is not up at once"] = (
        _up is False and _why == "exited" and _l.looks == 1)


# The time to come up is bounded by the number of looks too, not only
# by the clock: a clock that does not move must not hold the start
# forever. The stand-in's clock stands still and it never comes up; it
# gives up answering after 500 looks, so an unbounded wait ends here as
# "no answer" instead of hanging the procedure.
class FrozenLife(Life):
    def sleep(self, s):
        pass

    def run(self, args, timeout=None, **kw):
        if self.looks >= 500:
            raise RuntimeError("the stand-in stopped answering")
        return super().run(args, timeout=timeout, **kw)


_wait = getattr(selfupdate, "COME_UP_SECONDS", 0)
_fl = FrozenLife(down=10 ** 6)
try:
    _up, _why = selfupdate.stays_up(_fl.run, "ds", clock=_fl.clock,
                                    sleep=_fl.sleep, come_up=_wait)
except Exception as e:                                      # noqa: BLE001
    _up, _why = None, f"{type(e).__name__}: {e}"
checks["F13: with a clock that stands still, a ds that never comes up is "
       "not up (exited) after a bounded number of looks"] = (
    _up is False and _why == "exited" and _wait > 0
    and _fl.looks <= int(_wait / 2) + 2)


# ── C3: an outside restart is no crash, a boot may fail once ────────
# Measured on Docker 29.10.2 and Podman 4.9.4: `docker restart` leaves
# RestartCount at 0 (Podman sets a count back to 0) and gives a new
# StartedAt; between its stop and its start a look reads "exited". The
# count starts at 0 at every daemon start and every start by hand (a
# Docker reboot, Podman stop/start), so a count of 2 is two deaths in
# this life.
class Rows(Life):
    """A container that shows `rows`: `(from, status, count, started)`,
    the last row whose time has come. It answers only a question about
    a container (`--type container`): without one it answers as an image
    of that name would."""

    def __init__(self, rows, health="none"):
        super().__init__(health=health)
        self.rows, self.args = rows, []

    def run(self, args, timeout=None, **kw):
        self.looks += 1
        self.args.append(list(args))
        if "--type" not in args:
            return CP(1, "", "template: can't evaluate field State in type "
                             "image.InspectResponse\n")
        row = [r for r in self.rows if r[0] <= self.t][-1]
        return CP(0, f"{row[1]} {row[2]} 2026-12-03T09:00:{row[3]:06.3f}Z "
                     f"{self.health}\n")


def rows(*r, health="none", **kw):
    life = Rows(list(r), health=health)
    try:
        up, why = selfupdate.stays_up(life.run, "ds", clock=life.clock,
                                      sleep=life.sleep, **kw)
    except Exception as e:                                  # noqa: BLE001
        return None, f"{type(e).__name__}: {e}", life
    return up, why, life




class _UnhealthyEarly(Rows):
    """`unhealthy` from 6 s, dead from 20 s (a compose-overridden short
    check, a version that does not last the half minute)."""

    def run(self, args, timeout=None, **kw):
        self.health = "unhealthy" if self.t >= 6 else "starting"
        return super().run(args, timeout=timeout, **kw)


_ue = _UnhealthyEarly([(0, "running", 0, 0), (20, "exited", 0, 0)])
_up, _why = selfupdate.stays_up(_ue.run, "ds", clock=_ue.clock,
                                sleep=_ue.sleep, unhealthy_ok=True)
checks["C9: unhealthy_ok, unhealthy at 6 s and dead at 20 s: not up (the "
       "half minute decides, not the first verdict)"] = (
    _up is False and _why == "exited")
_ue = _UnhealthyEarly([(0, "running", 0, 0)])
_up, _why = selfupdate.stays_up(_ue.run, "ds", clock=_ue.clock,
                                sleep=_ue.sleep, unhealthy_ok=True)
checks["C9: …one that lasts it is kept, not before the window is over"] = (
    _up is True and _ue.t >= selfupdate.ALIVE_SECONDS)

_c = getattr(selfupdate, "COME_UP_SECONDS", 0)
_up, _why, _l = rows((0, "running", 0, 0), (9, "running", 0, 9))
checks["C3: one restart from outside at +9 s (new StartedAt, count 0) "
       "is no crash: up, after a whole window from that restart"] = (
    _up is True and _l.t >= 9 + _secs)
_up, _why, _l = rows((0, "running", 0, 0), (9, "running", 0, 9),
                     (21, "running", 0, 21))
# Since the live repeat of 21.12.2026 under a reason of its own: no
# verdict on the image.
checks["C3: …a second one is not up, as a restart from outside"] = (
    _up is False and _why == getattr(selfupdate, "RESTARTED_OUTSIDE",
                                     "restarted_outside"))
_up, _why, _l = rows((0, "running", 0, 0), (7, "exited", 0, 0),
                     (9, "running", 0, 9))
checks["C3: a look in the gap between its stop and start is repeated "
       "once: up"] = _up is True and _l.t >= 9 + _secs
_up, _why, _l = rows((0, "running", 0, 0), (7, "exited", 0, 0))
checks["C3: …a container that stays down is exited after that one repeat "
       "(not forever)"] = (
    _up is False and _why == "exited" and _l.t <= 7 + 4)
_up, _why, _l = rows((0, "running", 0, 0), (9, "running", 1, 9))
checks["C3: a death (the count rises) is restarted at once, as before"] = (
    _up is False and _why == "restarted")
_up, _why, _l = rows((0, "running", 0, 0), (9, "exited", 1, 9))
checks["C3: …and a not-running look with a count that rose is exited at "
       "once"] = _up is False and _why == "exited"
_up, _why, _l = rows((0, "running", 0, 0), (9, "running", 0, 9),
                     health="unhealthy")
checks["C3: an unhealthy one is not up, restart or not"] = (
    _up is False and _why == "unhealthy")
checks["C3: stays_up asks about a container (--type container)"] = (
    bool(_l.args) and all(a[-3:-1] == ["--type", "container"]
                          for a in _l.args))
_up, _why, _l = rows((0, "running", 0, 0))
checks["C3: …an image of that name does not answer for it"] = (
    _up is True)

# At a boot (with the proof of a cut-off watch): one failed start is
# forgiven, the second counts; a count of 2 at any look is restarted
# at once.
_kw = {"cut_off": True, "come_up": _c}
_up, _why, _l = rows((0, "running", 0, 0), (5, "running", 1, 5), **_kw)
checks["C3: at a boot, one rise of the count is forgiven and the "
       "window starts again"] = _up is True and _l.t >= 5 + _secs
_up, _why, _l = rows((0, "running", 0, 0), (5, "running", 1, 5),
                     (15, "running", 2, 15), **_kw)
checks["C3: …the second one is restarted"] = (
    _up is False and _why == "restarted")
_up, _why, _l = rows((0, "running", 1, 0), (15, "running", 2, 15), **_kw)
checks["C3: …also when the first death was before the first look"] = (
    _up is False and _why == "restarted")
_up, _why, _l = rows((0, "running", 1, 0), **_kw)
checks["C3: a first look at a count of 1 that then stays up is up"] = (
    _up is True)
for _st in ("running", "exited", "restarting", "created"):
    _up, _why, _l = rows((0, _st, 5, 0), **_kw)
    checks[f"C3: a first look at {_st} with a count of 5 is restarted "
           f"at once, nobody waits for come_up"] = (
        _up is False and _why == "restarted" and _l.looks == 1)
_up, _why, _l = rows((0, "running", 0, 0), (9, "exited", 2, 9), **_kw)
checks["C3: …a count of 2 at a look that is not running too"] = (
    _up is False and _why == "restarted")
_up, _why, _l = rows((0, "restarting", 1, 0), (6, "running", 1, 6), **_kw)
checks["C3: a first look at 'restarting' with a count of 1 is part of "
       "the allowance: up once it runs"] = _up is True
_up, _why, _l = rows((0, "restarting", 1, 0), **_kw)
checks["C3: …and waits no longer than come_up (restarted)"] = (
    _up is False and _why == "restarted" and _l.t <= _c + 2)
_up, _why, _l = rows((0, "running", 0, 0), (5, "restarting", 1, 5),
                     (9, "running", 1, 9), **_kw)
checks["C3: the pause of a first death (restarting, count 1) is "
       "forgiven too"] = _up is True and _l.t >= 9 + _secs
_up, _why, _l = rows((0, "running", 0, 0), (7, "exited", 0, 0),
                     (9, "running", 0, 9), **_kw)
checks["C3: the outside restart is forgiven with the proof as well"] = (
    _up is True)
# A podman restart sets the count back to 0 (measured by the plan): that
# fall is an outside restart, forgiven once, and a death after it is not
# forgiven a second time. A count that flips 0/1 never ends the watch
# without a bound of its own.
_up, _why, _l = rows((0, "running", 0, 0), (5, "running", 1, 5),
                     (10, "running", 0, 10), (15, "running", 1, 15), **_kw)
checks["C3: a death, a podman restart (count back to 0) and a second "
       "death: the second one is restarted"] = (
    _up is False and _why == "restarted")
_up, _why, _l = rows((0, "running", 1, 0), (5, "running", 0, 5),
                     (10, "running", 0, 5), **_kw)
checks["C3: …the fall alone is forgiven as an outside restart"] = (
    _up is True)
_up, _why, _l = rows((0, "running", 0, 0), (5, "running", 1, 5),
                     (10, "running", 0, 10), (15, "running", 1, 15),
                     (20, "running", 0, 20), (25, "running", 1, 25), **_kw)
checks["C3: …a flip of the count between 0 and 1 ends at the second "
       "death, not never"] = _up is False and _l.t <= 20
_up, _why, _l = rows((0, "running", 1, 0), (5, "running", 0, 5),
                     (10, "running", 1, 10), (15, "running", 0, 15), **_kw)
checks["C3: …a second fall of the count is a second outside restart"] = (
    _up is False and _why == getattr(selfupdate, "RESTARTED_OUTSIDE",
                                     "restarted_outside"))
_up, _why, _l = rows((0, "running", 1, 0), (5, "running", 0, 5),
                     **{**_kw, "cut_off": False})
checks["C3, other way: without the proof a fall of the count is "
       "restarted as before"] = _up is False and _why == "restarted"
_up, _why, _l = rows((0, "running", 0, 0), (5, "running", 1, 5),
                     come_up=_c)
checks["C3, other way: without the proof of a cut-off watch a rise of "
       "the count is restarted"] = _up is False and _why == "restarted"
_up, _why, _l = rows((0, "running", 5, 0))
checks["C3, other way: without it a count of 5 that does not move is "
       "judged as before (up)"] = _up is True
_up, _why, _l = rows((0, "restarting", 1, 0), (6, "running", 1, 6),
                     come_up=_c)
checks["C3, other way: without it a first look at 'restarting' is "
       "restarted at once"] = (_up is False and _why == "restarted"
                               and _l.looks == 1)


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
# F12: "no such container" is the daemon's answer, not a silence: a
# normal start without a sibling says nothing about the check.
checks["F12: …and no single-instance line in the log"] = (
    r["reached"] and "Single-instance check" not in r["out"])
r = start("ds", sibling=True, sibling_running=False)
checks["ds beside a stopped ds_old: nothing touched"] = (
    r["reached"] and not acted(r, "ds_old"))
r = start("ds", sibling=True, sibling_source="/srv/other")
checks["ds beside a ds_old on other data: nothing touched"] = (
    r["reached"] and not acted(r, "ds_old")
    and r["daemon"].c["ds_old"]["running"] is True)
# Which mount is the data's. A real container has more than one: the
# socket, and maybe a mount above the data directory or one whose path
# is longer. The stand-in gave each container the data mount alone, so
# picking it was never asked for.
def with_mounts(sibling_source, tmpfs=False):
    def cs(data):
        more = [
            # Longer than the data directory's path, and not above it.
            {"Type": "bind", "Source": "/srv/shared/registry-credentials",
             "Destination": data + "-registry-credentials"},
            # Above the data directory, listed after it.
            {"Type": "bind", "Source": "/srv/shared/tmp",
             "Destination": os.path.dirname(data)}]
        out = containers("ds", sibling=True, data=data,
                         sibling_source=sibling_source)
        for c in out.values():
            c["mounts"] = [] if tmpfs else more
            c["tmpfs"] = tmpfs
        return out
    return cs


r = start("ds", cs=with_mounts("/srv/other-data"))
checks["ds beside a ds_old on other data, both with the socket, a mount "
       "above the data directory and one with a longer path: the data "
       "mount is the one compared, nothing touched"] = (
    r["error"] is None and r["reached"] and not acted(r, "ds_old")
    and r["daemon"].c["ds_old"]["running"] is True)
r = start("ds", cs=with_mounts(SOURCE))
checks["…other way: the same mounts and the same data: ds_old is "
       "stopped"] = (
    r["error"] is None and bool(r["daemon"].verbs("stop", "ds_old")))
r = start("ds_old", cs=lambda data: {
    k: dict(v, running=True) for k, v in with_mounts("/srv/other-data")(
        data).items()})
checks["…ds_old beside a ds on other data with those mounts does not "
       "step down"] = (
    r["error"] is None and r["reached"] and r["exit"] is None
    and not acted(r, "ds_old") and not acted(r, "ds"))
r = start("ds", cs=with_mounts(SOURCE, tmpfs=True))
checks["a data directory on a mount with no source (tmpfs) is nobody's "
       "shared data: nothing touched"] = (
    r["error"] is None and r["reached"] and not acted(r, "ds_old")
    and r["daemon"].c["ds_old"]["running"] is True)
r = start("ds", sibling=True, silent=True)
checks["ds with a daemon that does not answer: normal start, one log line"] = (
    r["reached"] and r["exit"] is None
    and sum("Single-instance check" in ln and "gave up asking" not in ln
            for ln in r["out"].splitlines()) == 1)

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
# C4: the policy is left until ds has stayed up, so the start cannot know
# yet whether the daemon takes it; the sentence says what holds either
# way, and a refusal after the watch is a log line.
checks["…and where the policy stays, the same sentence (it says what a "
       "reboot does then) and a log line after the watch"] = (
    said(r, "pair_old_stopped") and not said(r, "pair_old_stopped_policy")
    and "would not set the restart policy of ds_old" in r["out"])
r = start("ds", sibling=True, full=True, refuse={"stop"})
checks["…and where the daemon would not stop it, to stop it by hand"] = (
    said(r, "pair_old_running") and not said(r, "pair_old_stopped"))
# Podman 4.9: neither the stop nor the policy. The rename advice was
# wrong there — a renamed copy keeps `restart: always` (delta audit over
# F12, measured for F12 M12 with the boot unit's own start command).
r = start("ds", sibling=True, full=True, refuse={"stop", "update"})
checks["F13: …and where the policy stayed as well, the sentence that keeps "
       "the image instead of advising a rename"] = (
    said(r, "pair_old_running_policy") and not said(r, "pair_old_running"))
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
    said(r, "pair_old_stopped_off") and NOTE not in r["data"])
# Its policy is `no` already and no settle follows: the sentence of the
# settle ("goes to `no` once ds has stayed up, a reboot can bring it back
# up") is not true there.
checks["…and not with the sentence of the settle, whose promises are "
       "false there"] = not said(r, "pair_old_stopped")
checks["…the sentence says the policy is `no` now, in every language"] = all(
    "goes to" not in EN0("pair_old_stopped_off", name="ds", old="ds_old")
    and "`no`" in get_translator(lang)("pair_old_stopped_off", name="ds",
                                       old="ds_old")
    and (lang == "en" or get_translator(lang)(
        "pair_old_stopped_off", name="ds", old="ds_old")
        != EN0("pair_old_stopped_off", name="ds", old="ds_old"))
    for lang in LANGS)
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
    r["error"] is None and said(r, "pair_old_stopped_off") and updated(r))

# F12: ds_old that took ds's place after ds did not stay up. The version
# file is the new version's (its start wrote it), the exit marker too: no
# "updated" from the version file, no hard kill.
r = start("ds_old", sibling=True, sibling_looping=True, full=True,
          prep=(no_marker, cut_log()))
checks["F12: ds_old that went back says no 'Docksentry updated' from the "
       "version file the new version wrote, and no hard kill"] = (
    r["error"] is None and bool(r["told"]) and not updated(r)
    and not any(EN("startup_hard_kill") in m for m in r["told"]))

r = start("ds_old", sibling=True, sibling_looping=True, refuse={"rm"},
          full=True, prep=(cut_log(), no_marker))
checks["F13: a refused take-back claims no hard kill and says no 'updated' from the version "
       "file the new version wrote"] = (
    r["error"] is None and bool(r["told"]) and not updated(r)
    and not any(EN("startup_hard_kill") in m for m in r["told"]))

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

for lang in LANGS:
    with open(os.path.join(APP, "lang", f"{lang}.json"), encoding="utf-8") as f:
        d = json.load(f)
    _en = json.load(open(os.path.join(APP, "lang", "en.json"),
                         encoding="utf-8"))
    _t = d.get("pair_rolled_back", "")
    checks[f"F12 {lang}: the going-back sentence, its own words, `{{name}}` "
           f"in backticks, both versions"] = (
        "`{name}`" in _t and "{new}" in _t and "{old}" in _t
        and (lang == "en" or _t != _en.get("pair_rolled_back")))

for lang in LANGS:
    with open(os.path.join(APP, "lang", f"{lang}.json"), encoding="utf-8") as f:
        d = json.load(f)
    _en = json.load(open(os.path.join(APP, "lang", "en.json"),
                         encoding="utf-8"))
    _t = d.get("pair_rolled_back_unrenamed", "")
    checks[f"F12 review {lang}: the going-back sentence for an unconfirmed "
           f"rename, its own words, `{{running}}` and `{{name}}`, both "
           f"versions, and not the 'runs as `{{name}}` again' one"] = (
        "`{running}`" in _t and "`{name}`" in _t and "{new}" in _t
        and "{old}" in _t and _t != d.get("pair_rolled_back")
        and (lang == "en" or _t != _en.get("pair_rolled_back_unrenamed")))

# F12: the Podman sentence (the policy stayed) no longer advises a
# rename alone — a renamed copy keeps `restart: always`, and the boot unit
# starts it beside `{name}` under a name nothing checks (measured on
# Podman 4.9.3 with the unit's own start command, limited to a throwaway
# container). It says to keep the image instead.
for lang in LANGS:
    with open(os.path.join(APP, "lang", f"{lang}.json"), encoding="utf-8") as f:
        d = json.load(f)
    _t = d.get("pair_old_stopped_policy", "")
    checks[f"F12 {lang}: the sentence where the policy stayed names keeping "
           f"the image (podman tag / docker tag) and removing `{{old}}`"] = (
        "`podman tag`" in _t and "`docker tag`" in _t
        and _t.rfind("`{old}`") > _t.find("`podman tag`"))
    _t = d.get("pair_old_running_policy", "")
    _en = json.load(open(os.path.join(APP, "lang", "en.json"),
                         encoding="utf-8"))
    checks[f"F13 {lang}: …and so does the one where it was not stopped "
           f"either, in its own words"] = (
        "`podman tag`" in _t and "`docker tag`" in _t
        and _t.rfind("`{old}`") > _t.find("`podman tag`")
        and (lang == "en" or _t != _en.get("pair_old_running_policy")))
# F12 (hi): the words hi.json uses elsewhere, not Latin-script English.
with open(os.path.join(APP, "lang", "hi.json"), encoding="utf-8") as f:
    _hi = json.load(f)
checks["F12 hi: the pair sentences say डेमॉन and रीस्टार्ट नीति, not "
       "\"daemon\" or \"restart policy\""] = all(
    "daemon" not in _hi.get(k, "daemon")
    and "restart policy" not in _hi.get(k, "restart policy")
    for k in KEYS) and "डेमॉन" in _hi.get("pair_old_running", "")

for lang in LANGS:
    with open(os.path.join(APP, "lang", f"{lang}.json"), encoding="utf-8") as f:
        d = json.load(f)
    _en = json.load(open(os.path.join(APP, "lang", "en.json"),
                         encoding="utf-8"))
    for _k, _need in (("pair_take_back_refused", ("`{name}`", "`{old}`")),
                      ("pair_rolled_back_log", ("{detail}",))):
        _t = d.get(_k, "")
        checks[f"F13 {lang}: {_k}, its own words, {', '.join(_need)}"] = (
            bool(_t) and all(x in _t for x in _need)
            and (lang == "en" or _t != _en.get(_k)))
# French: the self-update is not "mise à jour automatique", which fr.json
# uses for the automatic update of containers (delta audit over F12).
with open(os.path.join(APP, "lang", "fr.json"), encoding="utf-8") as f:
    _fr = json.load(f)
checks["F13 fr: the take-back and pair sentences don't call the self-update "
       "a \"mise à jour automatique\""] = all(
    "mise à jour automatique" not in _fr.get(k, "").lower()
    for k in ("pair_rolled_back", "pair_rolled_back_unrenamed") + KEYS)

# ── F14: delta audit over F13 ──────────────────────────────────────
_ROLLED = EN0("pair_rolled_back", name="ds", new="v9.9.9",
              old=f"v{_version.VERSION}")
_REFD = EN0("pair_take_back_refused", name="ds", old="ds_old", new="v9.9.9")
_NOANS = EN0("pair_take_back_noanswer", name="ds", old="ds_old",
             new="v9.9.9")
# Said at a later start, from the note a stop left: not "at this start"
# (F15).
_ROLLED_BEFORE = EN0("pair_rolled_back_before", name="ds", new="v9.9.9",
                     old=f"v{_version.VERSION}")
_UNREN_BEFORE = EN0("pair_rolled_back_unrenamed_before", name="ds",
                    running="ds_old", new="v9.9.9",
                    old=f"v{_version.VERSION}")


def _private_to(r, text, user="4242"):
    """`text` went to `user` alone: kept out of the Discord channels and
    delivered to them."""
    sent = [(m, sk) for m, sk in r["skips"] if text in m]
    return (bool(sent)
            and all(set(DISCORD_CHANNELS) <= set(sk) for _, sk in sent)
            and any(u == user and text in t for u, t in r["private"]))


# A — who asked stays as long as the cut-off watch of that container is
# open. Every start after the first has no marker left to read, and it
# dropped what the first had kept: a second start of ds inside the same
# watch, or ds_old's own start after a refused take-back, and the
# take-back after it told the Discord channels (delta audit over F13).
r = start("ds", sibling=False, my_looping=True, full=True,
          prep=(cut_log(), watch_reply(NEW_ID, _who)))
checks["F14: a second start of ds inside the same cut-off watch keeps who "
       "asked"] = (r["error"] is None and (r["watch_reply"] or {}) == {
    "id": NEW_ID, "reply_to": _who})
checks["F14: …and the proof with it, as it did not stay up"] = LOG in r["data"]
r = start("ds", sibling=False, helper=True, full=True,
          prep=(cut_log(), watch_reply(NEW_ID, {"discord_user": "1"}),
                asked({"discord_user": "2"})))
checks["F14: a fresh marker inside the watch replaces what was kept"] = (
    (r["watch_reply"] or {}).get("reply_to") == {"discord_user": "2"})
r = start("ds", sibling=False, helper=True, full=True,
          prep=(cut_log(), watch_reply(NEW_ID, _who), asked(None)))
checks["F14: …and a fresh one without a private ask drops it"] = (
    r["error"] is None and r["watch_reply"] is None)

# B — the refused take-back names the same self-update and its version:
# it takes the same route as the take-back, to who asked alone when they
# asked in private, else to every channel.
r = start("ds_old", sibling=True, sibling_looping=True, refuse={"rm"},
          full=True, prep=(cut_log(), watch_reply(NEW_ID, _who)))
checks["F14: a refused take-back after a private /selfupdate stays out of "
       "the Discord channels and goes to who asked"] = (
    _REFD != "pair_take_back_refused" and _private_to(r, _REFD))
checks["F14: …and ds_old's own start leaves who asked and the proof for "
       "the next try"] = (
    (r["watch_reply"] or {}).get("reply_to") == _who and LOG in r["data"])
r = start("ds_old", sibling=True, sibling_looping=True, refuse={"rm"},
          full=True, prep=(cut_log(), asked(_who)))
checks["F14: …from the marker the new version never read, too"] = (
    _private_to(r, _REFD))
r = start("ds_old", sibling=True, sibling_looping=True, refuse={"rm"},
          full=True, prep=cut_log())
checks["F14, other way: with nobody asking in private it goes to every "
       "channel"] = (
    any(_REFD in m and sk == () for m, sk in r["skips"]) and not r["private"])
# No answer to the remove is no refusal: the remove may have gone
# through, and the channels read "the daemon would not remove it".
r = start("ds_old", sibling=True, sibling_looping=True,
          refuse={"silent:rm"}, full=True, prep=cut_log())
checks["F14: a remove with no answer at the take-back says no answer, not "
       "a refusal"] = (
    r["error"] is None and _NOANS != "pair_take_back_noanswer"
    and any(_NOANS in m for m in r["told"])
    and not any(_REFD in m for m in r["told"]))
for lang in LANGS:
    with open(os.path.join(APP, "lang", f"{lang}.json"), encoding="utf-8") as f:
        d = json.load(f)
    _en = json.load(open(os.path.join(APP, "lang", "en.json"),
                         encoding="utf-8"))
    _t = d.get("pair_take_back_noanswer", "")
    checks[f"F14 {lang}: pair_take_back_noanswer, its own words, `{{name}}`, "
           f"`{{old}}`, {{new}}"] = (
        bool(_t) and all(x in _t for x in ("`{name}`", "`{old}`", "{new}"))
        and (lang == "en" or _t != _en.get("pair_take_back_noanswer")))

# A, #26 — the marker the new version never read is who asked, also once
# it is older than an hour: the host may come back that late. Read only
# when it belongs to the self-update whose watch was cut off (written
# before the helper's log).
r = start("ds_old", sibling=True, sibling_looping=True, full=True,
          prep=(cut_log(age=7100), asked(_who, fresh=False)))
checks["F14: a take-back after a host was down more than an hour still "
       "goes to who asked, from the marker of that self-update"] = (
    _private_to(r, _ROLLED))
r = start("ds_old", sibling=True, sibling_looping=True, full=True,
          prep=(cut_log(), asked(_who, fresh=False)))
checks["F14, other way: a marker from long before the helper's log is not "
       "this self-update's: every channel"] = (
    any(_ROLLED in m and sk == () for m, sk in r["skips"])
    and not r["private"])

# …while a fresh marker is who asked by main's own rule, whatever the
# times of the log say (written here ten minutes after it).
r = start("ds_old", sibling=True, sibling_looping=True, full=True,
          prep=(cut_log(age=600), asked(_who)))
checks["F14: a fresh marker the new version never read makes the take-back "
       "private by itself, also where it isn't tied to the log"] = (
    _private_to(r, _ROLLED))

# F — a ds that comes through its own start with an open proof, no
# helper watching, settles it. The proof stayed in /data, and a ds_old
# the user started by hand much later took back a ds that had run fine
# all along (delta audit over F13).
# The ds_old after it starts on the same data directory: on a fresh one
# it had no helper log at all and could not have taken anything back
# (delta audit over F14).
_d15 = tempfile.mkdtemp(prefix="f15same_")
r = start("ds", sibling=True, sibling_running=False, prep=cut_log(),
          dir=_d15)
checks["F14: a ds that stays up after a start with an open proof settles "
       "it: the proof goes"] = (
    r["reached"] and r["error"] is None and LOG not in r["data"]
    and "settled" in r["out"])
checks["F14: …and touches nothing else"] = (
    not acted(r, "ds_old") and not r["daemon"].verbs("rm")
    and not r["daemon"].verbs("rename"))
_r2 = start("ds_old", sibling=True, sibling_running=False, dir=_d15)
shutil.rmtree(_d15, ignore_errors=True)
checks["F14: …so a ds_old started by hand afterwards takes nothing back"] = (
    _r2["reached"] and not _r2["daemon"].verbs("rm")
    and _r2["refused"] is None and "ds" in _r2["daemon"].c)
r = start("ds", sibling=True, sibling_running=False, my_looping=True,
          prep=cut_log())
checks["F14, other way: a ds that does not stay up leaves the proof"] = (
    r["reached"] and LOG in r["data"])
# …also when its start runs on, with a log older than the helper's
# longest watch: the start took that log as an old one, and the proof
# went while ds still looped — a ds_old started by hand then found none.
r = start("ds", sibling=True, sibling_running=False, my_looping=True,
          full=True, prep=cut_log(age=2000))
checks["F14: …also through a whole start, with a log older than the "
       "helper's longest watch"] = (
    r["error"] is None and r["reached"] and LOG in r["data"])
r = start("ds", sibling=True, sibling_running=False, helper=True,
          prep=cut_log())
checks["F14, other way: …and so does one a helper still watches"] = (
    r["reached"] and LOG in r["data"]
    and not any(a[:2] == ["inspect", "--format"] and STAY in a
                and a[-1] == "ds" for a in r["daemon"].calls))
r = start("ds", sibling=True, sibling_running=False,
          prep=cut_log(cid="12" * 32))
checks["F14, other way: …and one whose proof names another container"] = (
    r["reached"] and LOG in r["data"])
# …and only the proof it watched for: one that names another container
# by the end of the watch (a new self-update's helper wrote its log
# meanwhile) is not ds's to end.
_d = tempfile.mkdtemp(prefix="f14s_")
_cfg = types.SimpleNamespace(selfupdate_helper_log=os.path.join(_d, LOG),
                             data_dir=_d)
cut_log()(_d)


def _new_watch(args, timeout=None, **kw):
    cut_log(cid="12" * 32)(_d)
    return CP(0, "running 0 2026-12-03T00:00:00Z none\n")


_settle = getattr(single_instance, "_settle_when_up", None)
if _settle:
    with contextlib.redirect_stdout(io.StringIO()):
        _settle(_cfg, _new_watch, "ds", NEW_ID)
checks["F14, other way: …a proof that names another container by the end "
       "of ds's own watch stays"] = (
    _settle is not None and os.path.exists(os.path.join(_d, LOG))
    and selfupdate.cut_off_watch(_cfg) == "12" * 32)
shutil.rmtree(_d, ignore_errors=True)
# …and "the proof stays, the next start tries again" after a refused
# remove holds for a log older than the helper's longest watch too: the
# start that went on beside ds took it (delta audit over F13).
r = start("ds_old", sibling=True, sibling_looping=True, refuse={"rm"},
          full=True, prep=cut_log(age=2000))
checks["F14: a refused take-back keeps the proof, also when the helper "
       "log is older than the helper's longest watch"] = (
    r["error"] is None and LOG in r["data"])
r = start("ds_old", sibling=True, sibling_looping=True, full=True,
          prep=cut_log(age=2000))
checks["F14: …and the next start, with the remove going through, takes "
       "the version back"] = took_back(r)

# G — a stop during the take-back is heard. Before the remove the stop
# ends ds_old at once, nothing touched; from the remove on, the take-back
# ends first (a stop between the remove and the rename left no container
# called ds), then ds_old exits.
for _verb in ("rm", "rename"):
    r = start("ds_old", sibling=True, sibling_looping=True, term_on=_verb,
              prep=(cut_log(), history(CUR_ROW)))
    checks[f"F14: a stop that comes at the take-back's {_verb} ends ds_old "
           f"(code 0)"] = r["exit"] == 0 and not r["reached"]
    checks[f"F14: …({_verb}) after the take-back is done: renamed to ds, "
           f"image left out, history marked"] = (
        "ds_old" not in r["daemon"].c and "ds" in r["daemon"].c
        and r["daemon"].c["ds"]["Id"] == OLD_ID
        and (r["refused"] or {}).get("image_id") == "sha256:" + NEW_ID
        and safe(lambda: r["history"][-1]["success"] is False))
r = start("ds_old", sibling=True, sibling_looping=True, term_on="stay",
          prep=cut_log())
checks["F14, other way: a stop during the watch ends ds_old with nothing "
       "touched"] = (
    r["exit"] == 0 and not r["daemon"].verbs("rm")
    and r["daemon"].c["ds"]["Id"] == NEW_ID and LOG in r["data"])

# Review of 0598f4f, A/#26 — who asked stays also once a start has
# read a marker older than an hour, when that marker is the cut-off
# watch's (`selfupdate.marker_reply`). main took the marker, only a fresh
# one counted, and the next take-back went to every Discord channel: the
# new version's own start after a host that was down more than an hour,
# or ds_old's start after a refused take-back.
r = start("ds", sibling=False, my_looping=True, full=True,
          prep=(cut_log(age=7100), asked(_who, fresh=False)))
checks["F14 review: ds's own start after a host was down more than an hour "
       "keeps who asked, from the marker of the cut-off watch"] = (
    r["error"] is None and (r["watch_reply"] or {}) == {
        "id": NEW_ID, "reply_to": _who}
    and "selfupdate_restart.json" not in r["data"])
r = start("ds", sibling=False, my_looping=True, full=True,
          prep=(cut_log(), asked(_who, fresh=False)))
checks["F14 review, other way: a marker older than an hour from long before "
       "the helper's log keeps nothing"] = (
    r["error"] is None and r["watch_reply"] is None)
r = start("ds_old", sibling=True, sibling_looping=True, refuse={"rm"},
          full=True, prep=(cut_log(age=7100), asked(_who, fresh=False)))
_kept = r["watch_reply"]
checks["F14 review: a refused take-back with a marker older than an hour "
       "goes to who asked and keeps them for the retry"] = (
    _private_to(r, _REFD) and (_kept or {}) == {
        "id": NEW_ID, "reply_to": _who})


def _kept_as(kept):
    def prep(data):
        if kept:
            with open(os.path.join(data, WATCH_REPLY), "w",
                      encoding="utf-8") as f:
                json.dump(kept, f)
    return prep


r = start("ds_old", sibling=True, sibling_looping=True, full=True,
          prep=(cut_log(age=7200), _kept_as(_kept)))
checks["F14 review: …and the retry that takes the version back goes to who "
       "asked alone"] = took_back(r) and _private_to(r, _ROLLED)

# Review of 0598f4f, G — a stop that came during the take-back: ds_old
# finishes it and exits before its start says it. The sentence went
# nowhere (the proof and who asked were gone with the take-back), and
# a stop from ds's next life had set ds_old's policy to `no` first: the
# only Docksentry left was down, said nothing, and stayed down at every
# boot. The take-back is left for the next start now, and ds_old gets
# ds's restart policy back with its name.
r = start("ds_old", sibling=True, sibling_looping=True, term_on="rm",
          my_policy="no", prep=(cut_log(), asked(_who)))
_note = r["note"]
checks["F14 review: a stop during the take-back leaves it for the next "
       "start, as ds"] = (
    r["exit"] == 0 and (_note or {}).get("name") == "ds"
    and safe(lambda: _note["rolled_back"]["rolled_back"] is True
             and _note["rolled_back"]["reply_to"] == _who))
checks["F14 review: …and ds_old, now ds, gets ds's restart policy back"] = (
    safe(lambda: r["daemon"].c["ds"]["policy"] == "always"
         and r["daemon"].c["ds"]["Id"] == OLD_ID))


def _note_as(note):
    def prep(data):
        if note:
            with open(os.path.join(data, NOTE), "w", encoding="utf-8") as f:
                json.dump(note, f)
    return prep


# A version file and no exit marker: ds_old left with os._exit, its
# exit marker unwritten, and that is no hard kill.
r = start("ds", sibling=False, full=True, prep=(no_marker, _note_as(_note)))
checks["F14 review: …the next start says the take-back, to who asked "
       "alone, and no hard kill"] = (
    r["error"] is None and r["reached"] and _private_to(r, _ROLLED_BEFORE)
    and NOTE not in r["data"]
    and not any(EN0("startup_hard_kill") in m for m in r["told"]))
r = start("ds_old", sibling=True, sibling_looping=True, my_policy="no",
          prep=(cut_log(), asked(_who)))
# Since F15 the policy goes back without a stop too (#3, below).
checks["F14 review, other way: a take-back with no stop in it leaves no "
       "note"] = took_back(r) and r["note"] is None

# Should-fix batch over aef95b2 — a remove or a rename with no answer
# may still have gone through. The take-back took the silence as "not
# done": after a remove that went through it said "no answer" and ran on
# as ds_old beside nothing, and after a rename that went through it said
# the rename was not confirmed. With a stop in the take-back it was
# worse: a remove with no answer left no note and no policy, and a lost
# rename left the note under ds_old, which ds's start threw away. Now
# the daemon is asked once more whether the container is there.
r = start("ds_old", sibling=True, sibling_looping=True, refuse={"lost:rm"},
          full=True, prep=cut_log())
checks["Should-fix: a remove with no answer that went through: the "
       "take-back goes on, ds_old takes the name and says it went back"] = (
    r["error"] is None and took_back(r) and any(_ROLLED in m
                                                for m in r["told"])
    and not any(_NOANS in m for m in r["told"]))
r = start("ds_old", sibling=True, sibling_looping=True,
          refuse={"lost:rm"}, term_on="rm", my_policy="no",
          prep=(cut_log(), asked(_who)))
checks["Should-fix: …with a stop in it, the take-back is left for the "
       "next start as ds, with ds's restart policy"] = (
    r["exit"] == 0 and safe(lambda: r["daemon"].c["ds"]["Id"] == OLD_ID
                            and r["daemon"].c["ds"]["policy"] == "always")
    and (r["note"] or {}).get("name") == "ds"
    and safe(lambda: r["note"]["rolled_back"]["rolled_back"] is True
             and r["note"]["rolled_back"]["reply_to"] == _who))
r = start("ds_old", sibling=True, sibling_looping=True,
          refuse={"silent:rm"}, term_on="rm", my_policy="no",
          prep=(cut_log(), asked(_who)))
checks["Should-fix, other way: a remove with no answer, ds still there, a "
       "stop in it: ds_old exits, no note, its policy as ds's start left "
       "it"] = (
    r["exit"] == 0 and r["note"] is None and not r["daemon"].verbs("update")
    and safe(lambda: r["daemon"].c["ds"]["Id"] == NEW_ID
             and r["daemon"].c["ds_old"]["policy"] == "no"))
r = start("ds_old", sibling=True, sibling_looping=True,
          refuse={"silent:rm", "dark:rm"}, term_on="rm", my_policy="no",
          prep=(cut_log(), asked(_who)))
_lost = r["note"]
checks["Should-fix: a remove with no answer and no answer whether ds is "
       "still there, a stop in it: the no-answer sentence is left for the "
       "next start, and ds_old gets ds's restart policy"] = (
    r["exit"] == 0 and (_lost or {}).get("name") == "ds_old"
    and safe(lambda: _lost["rolled_back"]["take_back_refused"] is True
             and _lost["rolled_back"]["noanswer"] is True
             and r["daemon"].c["ds_old"]["policy"] == "always"))
# docs/updates.md tells a reader to start the one the log names; here no
# rename was tried and ds (the looping new one) is still there, so the
# hint must name ds_old alone (should-fix over 0b449ea).
_hint = [ln for ln in r["out"].splitlines() if "starts it." in ln]
checks["Should-fix: …and its log names `docker start ds_old` alone, not "
       "ds, which is still there"] = (
    len(_hint) == 1 and "`docker start ds_old`" in _hint[0]
    and "`docker start ds`" not in _hint[0]
    and safe(lambda: r["daemon"].c["ds"]["Id"] == NEW_ID))
r = start("ds_old", sibling=False, full=True,
          prep=(no_marker, cut_log(), _note_as(_lost)))
checks["Should-fix: …ds_old's next start says it, to who asked alone"] = (
    r["error"] is None and r["reached"] and _private_to(r, _NOANS)
    and not any(EN0("startup_hard_kill") in m for m in r["told"]))
r = start("ds_old", sibling=True, sibling_looping=True,
          refuse={"lost:rename"}, full=True, prep=cut_log())
checks["Should-fix: a rename with no answer that went through: the start "
       "says it runs as ds again, not that the rename was not "
       "confirmed"] = (
    r["error"] is None and took_back(r)
    and any(_ROLLED in m for m in r["told"])
    and not any(_unren in m for m in r["told"]))
r = start("ds_old", sibling=True, sibling_looping=True,
          refuse={"lost:rename"}, term_on="rm", my_policy="no",
          prep=(cut_log(), asked(_who)))
_ren = r["note"]
checks["Should-fix: …with a stop in it, the note is under ds, and ds gets "
       "ds's restart policy"] = (
    r["exit"] == 0 and (_ren or {}).get("name") == "ds"
    and safe(lambda: r["daemon"].c["ds"]["Id"] == OLD_ID
             and r["daemon"].c["ds"]["policy"] == "always"))
r = start("ds", sibling=False, full=True, prep=(no_marker, _note_as(_ren)))
checks["Should-fix: …and ds's next start says it went back"] = (
    r["error"] is None and r["reached"] and _private_to(r, _ROLLED_BEFORE))
r = start("ds_old", sibling=True, sibling_looping=True,
          refuse={"silent:rename", "dark:rename"}, term_on="rm",
          my_policy="no", prep=(cut_log(), asked(_who)))
_unk = r["note"]
checks["Should-fix: a rename with no answer either way, a stop in it: the "
       "note is under ds_old and ds both"] = (
    r["exit"] == 0 and (_unk or {}).get("name") == "ds_old"
    and (_unk or {}).get("or_name") == "ds")
r = start("ds", sibling=False, full=True, prep=(no_marker, _note_as(_unk)))
checks["Should-fix: …the next start as ds says it runs as ds again"] = (
    r["error"] is None and r["reached"] and _private_to(r, _ROLLED_BEFORE))
r = start("ds_old", sibling=False, full=True,
          prep=(no_marker, cut_log(), _note_as(_unk)))
checks["Should-fix: …the next start as ds_old says the rename was not "
       "confirmed"] = (
    r["error"] is None and r["reached"] and _private_to(r, _UNREN_BEFORE))
r = start("ds", sibling=True, sibling_running=False, full=True,
          prep=(no_marker, _note_as(_unk)))
checks["Should-fix, other way: …a ds beside a ds_old that is still there "
       "is another container: nothing said about a take-back"] = (
    r["error"] is None and r["reached"] and _unk is not None
    and not any(x in m for m in r["told"]
                for x in (_ROLLED, _unren, _ROLLED_BEFORE, _UNREN_BEFORE)))
r = start("ds_old", sibling=True, sibling_looping=True,
          refuse={"silent:rename", "dark:rename"}, term_on="rm",
          my_policy="no", prep=(cut_log(), asked(_who)))
checks["Follow-up, other way: a rename that did not happen, no answer "
       "either way, a stop in it: ds_old, still ds_old, gets ds's restart "
       "policy"] = (
    r["exit"] == 0 and "ds" not in r["daemon"].c
    and safe(lambda: r["daemon"].c["ds_old"]["Id"] == OLD_ID
             and r["daemon"].c["ds_old"]["policy"] == "always"))

# Follow-up to fecf61d — the rename went through, its answer got lost,
# and the inspect after it got none either, with a stop in between: the
# name I run under is not known, `now` stayed ds_old, and the restart
# policy went to a name that was gone. The only Docksentry left, ds now,
# stayed down with `no`, and the log said `docker start ds_old`. The
# policy goes to my own id now, which a rename does not change.
r = start("ds_old", sibling=True, sibling_looping=True,
          refuse={"lost:rename", "dark:rename"}, term_on="rm",
          my_policy="no", prep=(cut_log(), asked(_who)))
_lostren = r["note"]
checks["Follow-up: a rename that went through with no answer either way, a "
       "stop in it: ds (ds_old before) gets ds's restart policy, asked by "
       "its id"] = (
    r["exit"] == 0 and "ds_old" not in r["daemon"].c
    and safe(lambda: r["daemon"].c["ds"]["Id"] == OLD_ID
             and r["daemon"].c["ds"]["policy"] == "always")
    and r["daemon"].verbs("update") == [["update", "--restart=always",
                                         OLD_ID]])
checks["Follow-up: …the log names both names to start it by hand"] = (
    "`docker start ds`" in r["out"] and "`docker start ds_old`" in r["out"])
checks["Follow-up: …the note is under ds_old and ds both"] = (
    (_lostren or {}).get("name") == "ds_old"
    and (_lostren or {}).get("or_name") == "ds")
r = start("ds", sibling=False, full=True,
          prep=(no_marker, _note_as(_lostren)))
checks["Follow-up: …and ds's next start says it went back, to who asked "
       "alone"] = (
    r["error"] is None and r["reached"] and _private_to(r, _ROLLED_BEFORE))

# ── F15: delta audit over F14 ──────────────────────────────────────
# D — ds watching itself, on the thread it runs on in production: every
# check above runs it in place (`SPAWN`), and nothing noticed when the
# thread never started.
import threading  # noqa: E402

_d15 = tempfile.mkdtemp(prefix="f15thr_")
single_instance.SPAWN = None
try:
    with contextlib.redirect_stdout(io.StringIO()):
        r = start("ds", sibling=True, sibling_running=False, prep=cut_log(),
                  dir=_d15)
        for _th in threading.enumerate():
            if _th.name == "pair-settle":
                _th.join(30)
    _left15 = os.path.exists(os.path.join(_d15, LOG))
finally:
    single_instance.SPAWN = lambda fn: fn()
    shutil.rmtree(_d15, ignore_errors=True)
checks["F15: a ds that stays up after a start with an open proof settles it "
       "on a thread of its own: the proof goes"] = (
    r["reached"] and r["error"] is None and not _left15
    and r["daemon"].verbs("inspect") != [])

# D — the self-watch ends the proof by the helper's rule: with a
# healthcheck, its first verdict, not only the half minute. Docksentry's
# own (60 s interval) is still `starting` at the end of that half minute,
# and the proof went for a ds that turned unhealthy a minute later.
# Since F16 only where the helper would have waited too: the old one was
# healthy before the stop (`h0`, in the helper log).
r = start("ds", sibling=True, sibling_running=False,
          prep=cut_log(h0="healthy"),
          my_health=["starting"] * 25 + ["unhealthy"])
checks["F15: a ds whose healthcheck is still starting after the half minute "
       "and then says unhealthy leaves the proof"] = (
    r["reached"] and r["error"] is None and LOG in r["data"]
    and "unhealthy" in r["out"])
r = start("ds", sibling=True, sibling_running=False,
          prep=cut_log(h0="healthy"),
          my_health=["starting"] * 25 + ["healthy"])
checks["F15: …one that then says healthy ends it"] = (
    r["reached"] and LOG not in r["data"] and "settled" in r["out"])
r = start("ds", sibling=True, sibling_running=False,
          prep=cut_log(h0="healthy"), my_health=["starting"])
checks["F15: …and one that never says ends it at the end of the helper's "
       "longest wait, as the helper keeps it then"] = (
    r["reached"] and LOG not in r["data"]
    and len([a for a in r["daemon"].calls if STAY in a])
    > selfupdate.HEALTH_WAIT_MAX // 2)

# F16 A — by the helper's rule, its h0 half too: the helper waits for the
# new one's verdict only where the old one was healthy before the stop.
# A Docksentry whose check never passes (SMTP alone, nothing for
# healthcheck.py to see) was kept by the helper after the half minute,
# and its own look waited for the verdict, read `unhealthy` and kept the
# proof at every start: a `<n>_old` started later took back a version
# that worked (delta audit 6 over F15).
for _h0, _how in (("unhealthy", "the old one was unhealthy before the stop"),
                  ("none", "the old one had no healthcheck"),
                  ("unknown", "the daemon gave the helper no health for the "
                              "old one"),
                  (None, "a log from a helper before F16, no h0 in it")):
    r = start("ds", sibling=True, sibling_running=False,
              prep=cut_log(h0=_h0),
              my_health=["starting"] * 25 + ["unhealthy"])
    _looks = len([a for a in r["daemon"].calls if STAY in a])
    checks[f"F16: {_how}: a ds still starting after the half minute ends "
           f"the proof then, as the helper keeps it then"] = (
        r["reached"] and r["error"] is None and LOG not in r["data"]
        and "settled" in r["out"] and 0 < _looks <= 20)
r = start("ds", sibling=True, sibling_running=False,
          prep=cut_log(h0="healthy"),
          my_health=["starting"] * 25 + ["unhealthy"])
checks["F16, other way: the old one healthy before the stop: the proof waits "
       "for the verdict and stays on unhealthy"] = (
    r["reached"] and r["error"] is None and LOG in r["data"]
    and "unhealthy" in r["out"]
    and len([a for a in r["daemon"].calls if STAY in a]) > 20)
# C9: the old one was still `starting` before the stop. The helper now
# watches as long as for `healthy`, up to the first verdict, so a death on
# the way there is a rollback; but `unhealthy` ends it as kept: nobody knows
# whether the old one would ever have passed its check. `_settle_when_up`
# the same: `unhealthy` settles the pair, a death still keeps the proof.
r = start("ds", sibling=True, sibling_running=False,
          prep=cut_log(h0="starting"),
          my_health=["starting"] * 25 + ["unhealthy"])
checks["C9: the old one still starting before the stop: a ds that is "
       "unhealthy after the half minute settles the pair, proof gone"] = (
    r["reached"] and r["error"] is None and LOG not in r["data"]
    and "settled" in r["out"]
    and len([a for a in r["daemon"].calls if STAY in a]) > 20)
r = start("ds", sibling=True, sibling_running=False,
          prep=cut_log(h0="starting"),
          my_health=["starting"] * 25 + ["healthy"])
checks["C9: …one that says healthy settles it too, after the same wait"] = (
    r["reached"] and LOG not in r["data"] and "settled" in r["out"]
    and len([a for a in r["daemon"].calls if STAY in a]) > 20)
r = start("ds", sibling=True, sibling_running=False,
          prep=cut_log(h0="starting"), my_health=["starting"])
checks["C9: …one that never says ends it at the end of the longest wait, "
       "as for healthy"] = (
    r["reached"] and LOG not in r["data"]
    and len([a for a in r["daemon"].calls if STAY in a])
    > selfupdate.HEALTH_WAIT_MAX // 2)
r = start("ds", sibling=True, sibling_running=False,
          prep=cut_log(h0="starting"), my_looping=True)
checks["C9: …but a ds that dies on the way there is no settling: the "
       "proof stays"] = (
    r["reached"] and r["error"] is None and LOG in r["data"]
    and "did not stay up" in r["out"])
# The h0 line is no container id: a log that ends with it (the reboot
# came before `docker run -d` wrote anything) proves no watch of anyone,
# whatever the daemon said for the health.
_d16 = tempfile.mkdtemp(prefix="f16h0_")
_cfg16 = types.SimpleNamespace(selfupdate_helper_log=os.path.join(_d16, LOG),
                               data_dir=_d16)
with open(os.path.join(_d16, LOG), "w", encoding="utf-8") as _f:
    _f.write(f"ds\n{WATCH}\n{H0} {NEW_ID}\n")
_none16 = selfupdate.cut_off_watch(_cfg16)
cut_log(h0="healthy")(_d16)
_both16 = (selfupdate.cut_off_watch(_cfg16),
           getattr(selfupdate, "cut_off_health", lambda c: "?")(_cfg16))
cut_log()(_d16)
_old16 = getattr(selfupdate, "cut_off_health", lambda c: "?")(_cfg16)
shutil.rmtree(_d16, ignore_errors=True)
checks["F16: the h0 line is not read as the new container's id"] = (
    _none16 == "" and _both16[0] == NEW_ID)
checks["F16: …and is read as what it is: healthy, and nothing for a log "
       "without it"] = _both16[1] == "healthy" and _old16 is None

# D — only the proof of my own container makes the start leave the log:
# one about another container (ds recreated by hand since) is an old
# log, and the start takes it. Nothing guarded the start's half.
r = start("ds", sibling=True, sibling_running=False, full=True,
          prep=cut_log(cid="12" * 32, age=2000))
checks["F15: a start whose open proof names another container takes the old "
       "log and does not watch itself"] = (
    r["error"] is None and r["reached"] and LOG not in r["data"]
    and not any(STAY in a and a[-1] == "ds" for a in r["daemon"].calls))

# E — a stop right after the take-back's own handler is set, before the
# remove: ds_old exits at once, nothing touched. No check reached that
# branch; the stand-in's stops come at daemon calls, and there is none
# before the remove.
r = start("ds_old", sibling=True, sibling_looping=True,
          term_when_set="on_term", prep=cut_log())
checks["F15: a stop before the take-back's remove ends ds_old (code 0) with "
       "nothing touched"] = (
    r["exit"] == 0 and not r["reached"] and not r["daemon"].verbs("rm")
    and not r["daemon"].verbs("rename") and not r["daemon"].verbs("update")
    and r["daemon"].c["ds"]["Id"] == NEW_ID and LOG in r["data"])

# E — a marker written after the cut-off watch's log is not that
# self-update's (a later /selfupdate whose helper never wrote): only the
# hour before the log counts.
r = start("ds_old", sibling=True, sibling_looping=True, full=True,
          prep=(cut_log(age=7300), asked(_who, fresh=False)))
checks["F15: a marker written after the cut-off watch's log does not make "
       "the take-back private"] = (
    took_back(r) and any(_ROLLED in m and sk == () for m, sk in r["skips"])
    and not r["private"])

# E — a pair check with no answer leaves an open proof alone: the start
# took a log older than the helper's longest watch, and a ds_old started
# by hand later found nothing.
r = start("ds", sibling=True, sibling_running=False, full=True,
          refuse={"inspect:ds_old"}, prep=cut_log(age=2000))
checks["F15: a start whose pair check got no answer leaves an open proof "
       "where it is"] = (
    r["error"] is None and r["reached"] and LOG in r["data"]
    and "did not answer" in r["out"])
r = start("ds", sibling=True, sibling_running=False, full=True,
          refuse={"inspect:ds_old"},
          prep=cut_log(age=2000, tail=selfupdate.HELPER_KEPT_LINE + "\n"))
checks["F15, other way: …and still takes a log whose watch ended"] = (
    r["error"] is None and r["reached"] and LOG not in r["data"])


# E — who asked is read before the watch: ds settling itself meanwhile
# ends the proof and takes the kept reply with it, and the take-back went
# to every channel.
def _settled_meanwhile(data):
    for _f in (LOG, WATCH_REPLY):
        try:
            os.unlink(os.path.join(data, _f))
        except OSError:
            pass


r = start("ds_old", sibling=True, sibling_looping=True, full=True,
          prep=(cut_log(), watch_reply(NEW_ID, _who)),
          during_watch=_settled_meanwhile)
checks["F15: who asked is read before the watch: a kept reply gone during "
       "it still makes the take-back private"] = (
    took_back(r) and _private_to(r, _ROLLED))

# E — the take-back gives ds_old ds's restart policy also without a stop
# in it: ds's next life sets ds_old's policy to `no` before its stop, and
# the stop may never come (delta audit over F14, #3).
r = start("ds_old", sibling=True, sibling_looping=True, my_policy="no",
          prep=cut_log())
checks["F15: a take-back with no stop in it still gives ds_old, now ds, "
       "ds's restart policy, by its id"] = (
    took_back(r) and r["note"] is None
    and safe(lambda: r["daemon"].c["ds"]["Id"] == OLD_ID
             and r["daemon"].c["ds"]["policy"] == "always")
    and r["daemon"].verbs("update") == [["update", "--restart=always",
                                         OLD_ID]])
# Review of d68d37b — a take-back whose remove is refused or gets no
# answer, with no stop in it: ds_old runs on, and ds's start had left it
# on `no`. Whoever followed the advice (remove ds, rename ds_old) kept
# the only Docksentry on `no`, and a reboot left it down.
# C11: where ds is known to be there it is `unless-stopped`, not `always`
# (decision of 04.12.); where nobody can say, ds's own policy stays.
for _why, _ref, _pol in (
        ("gets no answer, nor does whether ds is still there",
         {"silent:rm", "dark:rm"}, "always"),
        ("gets no answer, ds still there", {"silent:rm"}, "unless-stopped"),
        ("is refused", {"rm"}, "unless-stopped")):
    r = start("ds_old", sibling=True, sibling_looping=True, my_policy="no",
              refuse=_ref, prep=cut_log())
    checks[f"Review of d68d37b: a take-back whose remove {_why}, no stop "
           f"in it: ds_old runs on with ds's restart policy, by its id"] = (
        r["error"] is None and r["reached"] and r["exit"] is None
        and safe(lambda: r["daemon"].c["ds"]["Id"] == NEW_ID
                 and r["daemon"].c["ds_old"]["policy"] == _pol)
        and r["daemon"].verbs("update") == [["update", f"--restart={_pol}",
                                             OLD_ID]])
r = start("ds_old", sibling=True, sibling_looping=True, refuse={"rm"},
          term_on="rm", my_policy="no", prep=cut_log())
checks["Review of d68d37b, other way: a refused remove with a stop in it: "
       "ds_old exits, its policy as ds's start left it"] = (
    r["exit"] == 0 and not r["daemon"].verbs("update")
    and safe(lambda: r["daemon"].c["ds_old"]["policy"] == "no"))
# F16 B — and the next life of a looping ds, on the same data: its start
# sets ds_old's policy to `no` and stops it, so the policy the refused
# take-back gave it is gone again. Whoever follows the refused advice
# (remove ds, rename ds_old) has the only Docksentry stopped and on `no`:
# the advice says how to start it and give the policy back, as the
# no-answer one does (delta audit 6 over F15).
_d16b = tempfile.mkdtemp(prefix="f16ref_")
try:
    r = start("ds_old", sibling=True, sibling_looping=True, refuse={"rm"},
              my_policy="no", full=True, prep=cut_log(), dir=_d16b)
    r2 = start("ds", sibling=True, my_looping=True, dir=_d16b)
finally:
    shutil.rmtree(_d16b, ignore_errors=True)
_said16 = [m for m in r["told"] if "`ds_old`" in m and "`ds`" in m]
# C4: ds still stops ds_old at once, but its policy goes to `no` only
# once ds has stayed up, and this ds loops.
checks["F16: a refused take-back, then ds's next life on the same data: ds "
       "stops ds_old and, looping, leaves its policy and the proof"] = (
    r["error"] is None and r2["error"] is None
    and ["update", "--restart=no", "ds_old"] not in r2["daemon"].calls
    and r2["daemon"].verbs("stop") != [] and LOG in r2["data"])
checks["F16: …and the refused advice says how to start it after the rename "
       "and set its policy back"] = (
    len(_said16) == 1 and "`docker start ds`" in _said16[0]
    and "`docker update --restart=always ds`" in _said16[0]
    and "`no`" in _said16[0])

# E — a take-back said at a later start does not say "at this start".
r = start("ds_old", sibling=True, sibling_looping=True, term_on="rm",
          my_policy="no", prep=(cut_log(), asked(_who)))
r = start("ds", sibling=False, full=True,
          prep=(no_marker, _note_as(r["note"])))
checks["F15: a take-back said at the next start says it was an earlier "
       "start, not this one"] = (
    _ROLLED_BEFORE != "pair_rolled_back_before"
    and r["error"] is None and _private_to(r, _ROLLED_BEFORE)
    and not any(_ROLLED in m for m in r["told"]))
for lang in LANGS:
    _t15 = json.load(open(os.path.join(APP, "lang", f"{lang}.json"),
                          encoding="utf-8"))
    _en15 = json.load(open(os.path.join(APP, "lang", "en.json"),
                           encoding="utf-8"))
    checks[f"F15 {lang}: the said-later take-back sentences, their own words "
           f"and the same fields"] = all(
        bool(_t15.get(k)) and (lang == "en" or _t15[k] != _en15.get(k))
        and _t15[k] != _t15.get(k[:-len("_before")])
        and all(f"{{{f}}}" in _t15[k] for f in fields)
        for k, fields in (
            ("pair_rolled_back_before", ("name", "new", "old")),
            ("pair_rolled_back_unrenamed_before",
             ("name", "running", "new", "old"))))
    # E — the no-answer advice says the old one may be stopped with `no`
    # by then, and how to start it and set the policy back.
    _na = _t15.get("pair_take_back_noanswer", "")
    checks[f"F15 {lang}: pair_take_back_noanswer says how to start `{{name}}` "
           f"and give it its restart policy back"] = (
        "`docker start {name}`" in _na and "`docker update --restart=" in _na
        and "`no`" in _na)
    # F16 B — and so does the refused one, in its own words.
    _rf = _t15.get("pair_take_back_refused", "")
    checks[f"F16 {lang}: pair_take_back_refused says how to start `{{name}}` "
           f"and give it its restart policy back"] = (
        "`docker start {name}`" in _rf and "`docker update --restart=" in _rf
        and "`no`" in _rf and (lang == "en" or _rf != _en15.get(
            "pair_take_back_refused")))

# H — the start a rollback brought back is a self-update restart, both
# kinds: the helper's rollback and the take-back. Each term of
# `post_selfupdate_restart` could go and nothing noticed (delta audit
# over F13).
def rollback_note(data):
    with open(os.path.join(data, "selfupdate_rolled_back.json"), "w",
              encoding="utf-8") as f:
        json.dump({"version": "9.9.9", "reason": "exited",
                   "image": "ghcr.io/x/docksentry:latest",
                   "image_id": "sha256:" + "9" * 64}, f)


r = start("ds", sibling=False, full=True, prep=(deferred, rollback_note))
checks["F14: the start a helper's rollback brought back, with the deferred "
       "pass waiting, leaves the startup line to that pass"] = (
    r["error"] is None and r["reached"]
    and any("Self-update" in m or "9.9.9" in m for m in r["told"])
    and not any(_started in m for m in r["told"]))
r = start("ds_old", sibling=True, sibling_looping=True, full=True,
          prep=(cut_log(), deferred))
checks["F14: …and so does the start that took the version back"] = (
    r["error"] is None and took_back(r)
    and any(_ROLLED in m for m in r["told"])
    and not any(_started in m for m in r["told"]))

# The question about a container is never answered by an image or a
# volume of the same name (--type container), at the daemon's side too:
# the remove of ds went through and its answer was lost; an image called
# ds read as "ds is still there".
r = start("ds_old", sibling=True, sibling_looping=True, refuse={"lost:rm"},
          images={"ds"}, full=True, prep=cut_log())
checks["C3: a remove with no answer that went through, an image called ds "
       "beside it: still taken as gone, the take-back goes on"] = (
    r["error"] is None and took_back(r) and any(_ROLLED in m
                                                for m in r["told"])
    and not any(_NOANS in m for m in r["told"]))
_d = Daemon({}, images={"ds", "ds_updater", "ds_old"})
checks["C3: single_instance._inspect: a name that is only an image is no "
       "container"] = safe(lambda: single_instance._inspect(_d.run, "ds") is None
                           and single_instance._there(_d.run, "ds") is False)
checks["C3: helper_running: an image called ds_updater is no running helper"] = (
    safe(lambda: selfupdate.helper_running("ds", run=_d.run) is False))
checks["C3: every one of those asks with --type container"] = (
    bool(_d.calls) and all(a[0] != "inspect" or "container" in a
                           for a in _d.calls))

# ── C4: the new version proves itself before it disarms <n>_old ─────
# A reboot in the watch brought both up; ds set ds_old to `no`, stopped
# it and threw the proof away at once, then died every 20 s with no way
# back (measured on Docker, `always`). With `unless-stopped` only ds came
# up and looped. A helper that died while ds ran on left the proof for
# ever, and a daemon that gave no answer at the first look was never
# asked again.
def _at(d, pred):
    """Index of the first call that `pred` accepts, or None."""
    for i, a in enumerate(d.calls):
        if pred(a):
            return i
    return None


def _stay_ds(a):
    return STAY in a and a[-1] == "ds"


def _off(name):
    return lambda a: a == ["update", "--restart=no", name]


def _handed_back(r):
    d = r["daemon"]
    return (r["exit"] == 0 and not r["reached"]
            and ["start", "ds_old"] in d.calls
            and safe(lambda: d.c["ds"]["policy"] == "no"
                     and d.c["ds_old"]["running"]))


_dc4 = tempfile.mkdtemp(prefix="c4s4c_")
try:
    r1 = start("ds", sibling=True, my_looping=True, full=True,
               prep=cut_log(), dir=_dc4)
    r2 = start("ds", sibling=True, sibling_running=False, my_looping=True,
               my_restarts=1, dir=_dc4)
    r3 = start("ds", sibling=True, sibling_running=False, my_looping=True,
               my_restarts=2, dir=_dc4)
    r4 = start("ds_old", sibling=True, sibling_looping=True, dir=_dc4)
finally:
    shutil.rmtree(_dc4, ignore_errors=True)
checks["C4 s4c: both up after a reboot, ds dies: ds still stops ds_old at "
       "once, but leaves its restart policy and the proof alone"] = (
    r1["error"] is None and r1["reached"]
    and bool(r1["daemon"].verbs("stop", "ds_old"))
    and not r1["daemon"].verbs("update", "ds_old")
    and safe(lambda: r1["daemon"].c["ds_old"]["policy"] == "always")
    and LOG in r1["data"] and "did not stay up" in r1["out"])
checks["C4 s4c: …and its start says ds_old is stopped and kept"] = (
    said(r1, "pair_old_stopped"))
checks["C4 s4c: …its second life (one death) still runs as ds"] = (
    r2["error"] is None and r2["reached"] and r2["exit"] is None
    and ["start", "ds_old"] not in r2["daemon"].calls
    and LOG in r2["data"])
checks["C4 s4c: …its third life (two deaths) starts ds_old, sets its own "
       "policy to `no` and exits 0"] = (
    _handed_back(r3)
    and safe(lambda: r3["daemon"].c["ds_old"]["policy"] == "always"))
_d3 = r3["daemon"]
_st3 = _at(_d3, lambda a: a == ["start", "ds_old"])
_looks3 = [i for i, a in enumerate(_d3.calls)
           if _st3 is not None and i > _st3 and a[:1] == ["inspect"]
           and a[-1] == "ds_old" and "--format" not in a]
checks["C4 s4c: …the policy goes last, after ds_old was seen running "
       "twice"] = safe(lambda: len(_looks3) >= 2
                       and _looks3[-1] < _at(_d3, _off(NEW_ID)))
checks["C4 s4c: …and ds_old, started, takes the version back"] = (
    took_back(r4))

_dc4u = tempfile.mkdtemp(prefix="c4s4d_")
try:
    r1 = start("ds", sibling=True, sibling_running=False,
               sibling_policy="unless-stopped", my_policy="unless-stopped",
               my_looping=True, prep=cut_log(), dir=_dc4u)
    r2 = start("ds", sibling=True, sibling_running=False,
               sibling_policy="unless-stopped", my_policy="unless-stopped",
               my_looping=True, my_restarts=2, dir=_dc4u)
finally:
    shutil.rmtree(_dc4u, ignore_errors=True)
checks["C4 unless-stopped: only ds came up and loops: at two deaths it "
       "starts ds_old and exits"] = (
    r1["reached"] and LOG in r1["data"] and _handed_back(r2)
    and safe(lambda: r2["daemon"].c["ds_old"]["policy"] == "unless-stopped"))

r = start("ds", sibling=True, sibling_running=False, my_restarts=2,
          refuse={"start"}, prep=cut_log())
checks["C4: ds_old cannot be started: ds goes on, keeps its policy, one "
       "log line"] = (
    r["error"] is None and r["reached"] and r["exit"] is None
    and not r["daemon"].verbs("update", NEW_ID)
    and safe(lambda: r["daemon"].c["ds"]["policy"] == "always")
    and "ds_old" in r["out"] and "would not start" in r["out"])
checks["C3: …and ds, at a count of 2, does not settle: the proof stays for "
       "ds_old, as ds_old would judge it"] = (
    LOG in r["data"] and "settled" not in r["out"])
r = start("ds", sibling=True, sibling_running=False, my_restarts=2,
          sibling_start_dies=1, prep=cut_log())
checks["C4: ds_old starts and dies within the two looks: ds goes on and "
       "keeps its policy"] = (
    r["error"] is None and r["reached"] and r["exit"] is None
    and ["start", "ds_old"] in r["daemon"].calls
    and not r["daemon"].verbs("update", NEW_ID)
    and "did not stay running" in r["out"])
r = start("ds", sibling=True, my_restarts=2, prep=cut_log())
checks["C4: two deaths and ds_old already running: it is not stopped, ds "
       "exits"] = (
    r["exit"] == 0 and not r["reached"]
    and not r["daemon"].verbs("stop", "ds_old")
    and ["start", "ds_old"] not in r["daemon"].calls
    and safe(lambda: r["daemon"].c["ds_old"]["running"]
             and r["daemon"].c["ds"]["policy"] == "no"))
r = start("ds", sibling=True, my_restarts=2, sibling_policy="no",
          prep=cut_log())
checks["C4: …a running ds_old on `no` gets ds's policy before ds goes to "
       "`no`: a reboot never leaves neither"] = (
    r["exit"] == 0
    and safe(lambda: r["daemon"].c["ds_old"]["policy"] == "always"
             and r["daemon"].c["ds"]["policy"] == "no"))
_slept = []
single_instance.SLEEP = _slept.append
try:
    r = start("ds", sibling=True, sibling_running=False, my_restarts=2,
              refuse={"update"}, prep=cut_log())
finally:
    single_instance.SLEEP = lambda s: None
checks["C4: the daemon refuses ds's own policy: ds exits anyway, after a "
       "pause of 5 s"] = (
    r["exit"] == 0 and ["start", "ds_old"] in r["daemon"].calls
    and 5 in _slept)
_slept = []
single_instance.SLEEP = _slept.append
try:
    r = start("ds", sibling=True, sibling_running=False, my_restarts=2,
              prep=cut_log())
finally:
    single_instance.SLEEP = lambda s: None
checks["C4: …and without a refusal no such pause"] = (
    r["exit"] == 0 and 5 not in _slept)
r = start("ds", sibling=True, sibling_running=False, my_restarts=2,
          refuse={"inspect:ds_updater"}, prep=cut_log())
checks["C4: no answer whether the helper runs: no hand-back"] = (
    r["error"] is None and r["reached"]
    and ["start", "ds_old"] not in r["daemon"].calls
    and not r["daemon"].verbs("update", NEW_ID))
r = start("ds", sibling=True, sibling_running=False, my_restarts=2,
          helper=True, prep=cut_log())
checks["C4: …nor while the helper runs"] = (
    r["error"] is None and r["reached"]
    and ["start", "ds_old"] not in r["daemon"].calls)
r = start("ds", sibling=True, sibling_running=False, my_restarts=2)
checks["C4: …nor without the proof"] = (
    r["error"] is None and r["reached"]
    and ["start", "ds_old"] not in r["daemon"].calls)
r = start("ds", sibling=True, sibling_running=False, my_restarts=2,
          sibling_source="/srv/other", prep=cut_log())
checks["C4: …nor for a ds_old on other data"] = (
    r["error"] is None and r["reached"]
    and ["start", "ds_old"] not in r["daemon"].calls)
r = start("ds", sibling=True, my_restarts=0, prep=cut_log())
checks["C4: ds started by hand afterwards (count 0): runs and stops "
       "ds_old, the way out of the rule"] = (
    r["error"] is None and r["reached"] and r["exit"] is None
    and bool(r["daemon"].verbs("stop", "ds_old"))
    and ["start", "ds_old"] not in r["daemon"].calls)


def restart_asked(age=0, ts=None):
    """The marker `/restart` leaves before its own SIGTERM
    (`selfrestart.record_request`)."""
    def prep(data):
        with open(os.path.join(data, "restart_request.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"ts": ts if ts is not None else time.time() - age,
                       "by": "telegram"}, f)
    return prep


def _not_handed(r):
    d = r["daemon"]
    return (r["error"] is None and r["reached"] and r["exit"] is None
            and ["start", "ds_old"] not in d.calls
            and not d.verbs("update", NEW_ID)
            and safe(lambda: d.c["ds"]["policy"] == "always"))


# `/restart` is Docksentry's own SIGTERM, and the restart policy brings it
# back: RestartCount goes up as for a death (measured on Docker 29.5.3 and
# 29.10.2: a container on `always` or `unless-stopped` that SIGTERMs
# itself and exits 0 went 1, 2, 3...).
# Two of them while ds still proved itself handed a good version back.
# The settle is held here: still running, as for 30 s up to 900 s.
_held_r = []
single_instance.SPAWN = _held_r.append
_dr = tempfile.mkdtemp(prefix="c4rs_")
_drb = tempfile.mkdtemp(prefix="c4rb_")
try:
    r1 = start("ds", sibling=True, full=True, prep=cut_log(h0="healthy"),
               dir=_dr)
    r2 = start("ds", sibling=True, sibling_running=False, my_restarts=1,
               full=True, prep=restart_asked(), dir=_dr)
    r3 = start("ds", sibling=True, sibling_running=False, my_restarts=2,
               full=True, prep=restart_asked(), dir=_dr)
    r4 = start("ds", sibling=True, sibling_running=False, my_restarts=3,
               full=True, dir=_dr)
    r5 = start("ds", sibling=True, sibling_running=False, my_restarts=4,
               full=True, dir=_dr)
    # The same two restarts, then a reboot: RestartCount starts at 0
    # again, and two deaths in the new daemon life are two deaths, also
    # where the life between them wrote nothing down (the daemon gave
    # no answer at its start).
    b = [start("ds", sibling=True, full=True, prep=cut_log(h0="healthy"),
               dir=_drb)]
    b.append(start("ds", sibling=True, sibling_running=False, my_restarts=1,
                   full=True, prep=restart_asked(), dir=_drb))
    b.append(start("ds", sibling=True, sibling_running=False, my_restarts=2,
                   full=True, prep=restart_asked(), dir=_drb))
    b.append(start("ds", sibling=True, full=True, dir=_drb))
    b.append(start("ds", sibling=True, sibling_running=False, my_restarts=2,
                   full=True, dir=_drb))
finally:
    single_instance.SPAWN = lambda fn: fn()
    single_instance._PAIR["on"] = False
    single_instance._SETTLING.clear()
    shutil.rmtree(_dr, ignore_errors=True)
    shutil.rmtree(_drb, ignore_errors=True)
checks["C4 /restart: two of them while ds still proves itself are no two "
       "deaths: ds runs on, ds_old stays stopped, the proof stays"] = (
    r1["reached"] and _not_handed(r2) and _not_handed(r3)
    and LOG in r3["data"])
checks["C4 /restart: …a death after them counts, one is not two"] = (
    _not_handed(r4))
checks["C4 /restart: …and the second death hands back"] = _handed_back(r5)
checks["C4 /restart: …after a reboot the restarts before it no longer "
       "count: two deaths in the new daemon life hand back"] = (
    _not_handed(b[2]) and b[3]["reached"] and _handed_back(b[4]))

# A version that dies before the start reads the marker leaves it lying:
# it counts for one life only.
_dl = tempfile.mkdtemp(prefix="c4rl_")
try:
    r1 = start("ds", sibling=True, sibling_running=False, my_looping=True,
               prep=cut_log(), dir=_dl)
    r2 = start("ds", sibling=True, sibling_running=False, my_looping=True,
               my_restarts=1, prep=restart_asked(age=60), dir=_dl)
    r3 = start("ds", sibling=True, sibling_running=False, my_looping=True,
               my_restarts=2, dir=_dl)
    r4 = start("ds", sibling=True, sibling_running=False, my_looping=True,
               my_restarts=3, dir=_dl)
finally:
    shutil.rmtree(_dl, ignore_errors=True)
checks["C4 /restart: a marker no start read counts once: the deaths after "
       "it are deaths"] = (
    "restart_request.json" in r3["before"]
    and _not_handed(r3) and _handed_back(r4))
_ds = tempfile.mkdtemp(prefix="c4rx_")
try:
    r1 = start("ds", sibling=True, sibling_running=False, my_looping=True,
               prep=cut_log(), dir=_ds)
    r2 = start("ds", sibling=True, sibling_running=False, my_looping=True,
               my_restarts=1, full=True, prep=restart_asked(age=7200),
               dir=_ds)
    r3 = start("ds", sibling=True, sibling_running=False, my_looping=True,
               my_restarts=2, dir=_ds)
finally:
    shutil.rmtree(_ds, ignore_errors=True)
checks["C4 /restart: …and a marker older than an hour is no restart "
       "asked for"] = _handed_back(r3)
# A `/restart` the daemon's own restart cut across: the first start of
# the new daemon life (count 0) finds the marker, and no death went with it.
_d0 = tempfile.mkdtemp(prefix="c4r0_")
try:
    r1 = start("ds", sibling=True, my_looping=True, full=True,
               prep=(cut_log(), restart_asked()), dir=_d0)
    r2 = start("ds", sibling=True, sibling_running=False, my_looping=True,
               my_restarts=1, dir=_d0)
    r3 = start("ds", sibling=True, sibling_running=False, my_looping=True,
               my_restarts=2, dir=_d0)
finally:
    shutil.rmtree(_d0, ignore_errors=True)
checks["C4 /restart: …and one found at count 0 takes no death off"] = (
    r1["reached"] and _not_handed(r2) and _handed_back(r3))

r = start("ds", sibling=True, sibling_restarting=True, my_restarts=2,
          prep=cut_log())
checks["C4: ds_old reads running and restarting together in the looks: no "
       "hand-back, ds keeps its policy"] = (
    r["error"] is None and r["reached"] and r["exit"] is None
    and not r["daemon"].verbs("update", NEW_ID)
    and safe(lambda: r["daemon"].c["ds"]["policy"] == "always")
    and "did not stay running" in r["out"])
r = start("ds", sibling=True, sibling_running=False, helper=True,
          helper_gone_after=3, my_restarts=2, prep=cut_log())
checks["C4: the helper dies in the watch of a ds that died twice before: "
       "the pair thread does not hand back while the whole start runs"] = (
    r["error"] is None and r["reached"] and r["exit"] is None
    and ["start", "ds_old"] not in r["daemon"].calls
    and not r["daemon"].verbs("update", NEW_ID)
    and safe(lambda: r["daemon"].c["ds"]["policy"] == "always"))

# A good version: ds_old's policy goes to `no` and the proof goes only
# after ds has stayed up.
r = start("ds", sibling=True, prep=cut_log())
_d = r["daemon"]
checks["C4: a good version: stop first, then the watch of itself, then "
       "ds_old's policy `no`, and the proof goes"] = (
    r["error"] is None and LOG not in r["data"] and safe(
        lambda: _at(_d, lambda a: a[:1] == ["stop"] and a[-1] == "ds_old")
        < _at(_d, _stay_ds) < _at(_d, _off("ds_old")))
    and safe(lambda: _d.c["ds_old"]["policy"] == "no")
    and "settled" in r["out"])
r = start("ds", sibling=True)
_d = r["daemon"]
checks["C4: …also without a proof the policy waits for the watch"] = (
    r["error"] is None and safe(
        lambda: _at(_d, _stay_ds) < _at(_d, _off("ds_old")))
    and safe(lambda: _d.c["ds_old"]["policy"] == "no"))
r = start("ds", sibling=True, my_looping=True)
# No proof of a cut-off watch: ds_old takes nothing back whatever happens,
# so its policy could only bring it up beside a ds that never settled. It
# goes to no after the watch, not before it.
checks["C4: …and a ds that does not stay up, with no proof: ds_old's "
       "policy goes to no after the watch anyway"] = (
    r["error"] is None
    and safe(lambda: r["daemon"].c["ds_old"]["policy"] == "no")
    and safe(lambda: _at(r["daemon"], _stay_ds)
             < _at(r["daemon"], _off("ds_old")))
    and "did not settle" in r["out"])
r = start("ds", sibling=True, my_looping=True, prep=cut_log())
checks["C4: …with the proof, a ds that does not stay up leaves ds_old's "
       "policy (its way back)"] = (
    r["error"] is None and not r["daemon"].verbs("update", "ds_old")
    and safe(lambda: r["daemon"].c["ds_old"]["policy"] == "always")
    and LOG in r["data"])

# The helper killed in the watch, ds healthy: ds settles it itself. Then
# ds is stopped by hand and ds_old started thirty days later: nothing is
# taken back, nothing refused.
_dc4h = tempfile.mkdtemp(prefix="c4helper_")
try:
    r1 = start("ds", sibling=True, sibling_running=False, helper=True,
               helper_gone_after=3, prep=cut_log(), dir=_dc4h)
    r2 = start("ds_old", sibling=True, sibling_running=False, dir=_dc4h)
finally:
    shutil.rmtree(_dc4h, ignore_errors=True)
checks["C4: a helper killed in the watch while ds runs: ds asks on, finds "
       "it gone and settles the proof itself"] = (
    r1["error"] is None and r1["reached"] and LOG not in r1["data"]
    and "settled" in r1["out"])
checks["C4: …so ds stopped by hand and ds_old started 30 days later: ds "
       "stays, nothing refused"] = (
    r2["error"] is None and "ds" in r2["daemon"].c
    and r2["daemon"].c["ds"]["Id"] == NEW_ID
    and not r2["daemon"].verbs("rm") and r2["refused"] is None)
r = start("ds", sibling=True, sibling_running=False, helper=True,
          prep=cut_log(tail=selfupdate.HELPER_KEPT_LINE + "\n"),
          helper_gone_after=3)
checks["C4: …a helper that finished normally: nothing"] = (
    r["error"] is None and r["reached"] and "settled" not in r["out"]
    and not [a for a in r["daemon"].calls if STAY in a])
r = start("ds", sibling=True, sibling_running=False, helper=True,
          prep=cut_log())
checks["C4: …a helper that runs on: asked at most 2 x HEALTH_WAIT_MAX, "
       "then one log line, the proof left to it"] = (
    r["error"] is None and r["reached"] and LOG in r["data"]
    and 2 * selfupdate.HEALTH_WAIT_MAX // selfupdate.WATCH_POLL - 3
    <= len([a for a in r["daemon"].calls if "ds_updater" in a])
    <= 2 * selfupdate.HEALTH_WAIT_MAX // selfupdate.WATCH_POLL + 3
    and "still runs" in r["out"])

# No answer at the first look, an answer later: looked at again.
r = start("ds", sibling=True, dark_first={"ds_old": 1}, prep=cut_log())
checks["C4: no answer about ds_old at the boot, an answer later: ds_old "
       "stopped, ds settles"] = (
    r["error"] is None and r["reached"]
    and bool(r["daemon"].verbs("stop", "ds_old"))
    and safe(lambda: r["daemon"].c["ds_old"]["policy"] == "no")
    and LOG not in r["data"] and "settled" in r["out"])
r = start("ds", sibling=True, refuse={"inspect:ds_old"}, prep=cut_log())
checks["C4: …no answer for good: asked until HEALTH_WAIT_MAX + 120 s, one "
       "log line, nothing touched"] = (
    r["error"] is None and r["reached"] and LOG in r["data"]
    and not r["daemon"].verbs("stop")
    and (selfupdate.HEALTH_WAIT_MAX + 120) // selfupdate.WATCH_POLL - 3
    <= len([a for a in r["daemon"].calls
            if a[:1] == ["inspect"] and a[-1] == "ds_old"])
    <= (selfupdate.HEALTH_WAIT_MAX + 120) // selfupdate.WATCH_POLL + 3
    and "gave up" in r["out"])

r = start("ds", sibling=True, my_looping=True, full=True,
          prep=cut_log(age=2000))
checks["C4: ds stops ds_old after a host that was off longer than the "
       "helper's longest watch: the start still leaves the proof"] = (
    r["error"] is None and r["reached"] and LOG in r["data"]
    and bool(r["daemon"].verbs("stop", "ds_old")))
r = start("ds", sibling=True, helper=True, helper_gone_after=3,
          prep=cut_log())
checks["C4: ds_old running beside ds while the helper watches: nothing at "
       "the start, and once the helper is gone ds stops it and settles"] = (
    r["error"] is None and r["reached"]
    and bool(r["daemon"].verbs("stop", "ds_old"))
    and safe(lambda: r["daemon"].c["ds_old"]["policy"] == "no")
    and LOG not in r["data"])
r = start("ds", sibling=True, sibling_running=False, my_restarts=2,
          dark_nth={"ds_old": {2}}, prep=cut_log())
checks["C4: a hand-back whose look at the started ds_old got no answer: "
       "ds asks again and stops the ds_old that runs now"] = (
    r["error"] is None and r["reached"] and r["exit"] is None
    and ["start", "ds_old"] in r["daemon"].calls
    and bool(r["daemon"].verbs("stop", "ds_old"))
    and safe(lambda: not r["daemon"].c["ds_old"]["running"]))

# While ds proves itself, no self-update: the next helper begins with
# `rm -f ds_old`, the only way back. After a settle that ended unhealthy
# they go again.
_held = []


def _door():
    """/selfupdate through the real `selfupdate.run`, up to its gates:
    the first message it sends, or what it would resolve next."""
    said = []
    _cfg = types.SimpleNamespace(
        selfupdate_helper_log=os.path.join(tempfile.gettempdir(),
                                           "c4-no-such-log"),
        data_dir=tempfile.gettempdir())
    ctx = types.SimpleNamespace(config=_cfg, t=lambda k, **kw: f"<{k}>",
                                send_message=said.append)
    from update_checker import UpdateChecker as _UCd
    saved = (_UCd.__dict__["inspect_self"], selfupdate.resolve_target,
             container_backend._default_backend)
    _UCd.inspect_self = staticmethod(lambda *a, **k: {
        "Name": "/ds", "Image": "sha256:" + NEW_ID,
        "Config": {"Image": "ghcr.io/x/docksentry:latest"}})
    selfupdate.resolve_target = lambda *a, **k: (None, "<past the gates>")
    container_backend._default_backend = Daemon({})
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            selfupdate.run(ctx)
    finally:
        (_UCd.inspect_self, selfupdate.resolve_target,
         container_backend._default_backend) = saved
    return said


single_instance.SPAWN = _held.append
try:
    r = start("ds", sibling=True, sibling_running=False,
              prep=cut_log(h0="none"), my_health="unhealthy")
    _while = _door()
    _second = start("ds", sibling=True, sibling_running=False,
                    prep=cut_log())
    _n_held = len(_held)
    for _fn in list(_held):
        with contextlib.redirect_stdout(io.StringIO()):
            _fn()
    _after = _door()
finally:
    single_instance.SPAWN = lambda fn: fn()
checks["C4: /selfupdate while ds still proves itself: refused with "
       "selfupdate_helper_watching"] = (
    r["reached"] and _while == ["<selfupdate_helper_watching>"])
checks["C4: …at most one such watch per process"] = _n_held == 1
checks["C4: …after a watch that ended unhealthy, allowed again"] = (
    _after == ["<past the gates>"])
_during = []
r = start("ds", sibling=True, sibling_running=False, helper=True,
          helper_gone_after=3, prep=cut_log(),
          during_watch=lambda data: _during.append(_door()))
checks["C4: …also while ds watches itself after a helper that died"] = (
    r["reached"] and _during == [["<selfupdate_helper_watching>"]])

for lang in LANGS:
    _t4 = json.load(open(os.path.join(APP, "lang", f"{lang}.json"),
                         encoding="utf-8")).get("pair_old_stopped", "")
    checks[f"C4 {lang}: pair_old_stopped no longer claims the policy is set "
           f"or advises a rename: `no` comes later, keep the image"] = (
        "`no`" in _t4 and "`docker tag`" in _t4 and "`podman tag`" in _t4
        and "`{old}`" in _t4 and "`{name}`" in _t4)


# ── C11: what a take-back leaves behind ────────────────────────────
PENDING = "pair_take_back_pending.json"
_NOPOL_REFD = EN0("pair_take_back_refused_nopolicy", name="ds",
                  old="ds_old", new="v9.9.9")
_NOPOL_NOANS = EN0("pair_take_back_noanswer_nopolicy", name="ds",
                   old="ds_old", new="v9.9.9")


def _pol(r, name="ds_old"):
    return safe(lambda: r["daemon"].c[name]["policy"])


def _pol_is(r, want, name="ds_old"):
    try:
        return r["daemon"].c[name]["policy"] == want
    except Exception:                                       # noqa: BLE001
        return False


# 1 — a remove refused, or not answered with ds still there: ds_old runs
# on, so it comes back with a reboot under unless-stopped, not always.
for _was, _want in (("always", "unless-stopped"),
                    ("unless-stopped", "unless-stopped"),
                    ("no", "no")):
    for _how, _ref in (("refused", {"rm"}), ("not answered, ds still "
                                               "there", {"silent:rm"})):
        r = start("ds_old", sibling=True, sibling_looping=True, refuse=_ref,
                  sibling_policy=_was, my_policy="no", prep=cut_log())
        checks[f"C11: a remove {_how}, ds has {_was}: ds_old gets {_want}"] = (
            r["error"] is None and _pol_is(r, _want))
r = start("ds_old", sibling=True, sibling_looping=True, refuse={"rm"},
          sibling_policy="on-failure", my_policy="no", prep=cut_log())
checks["C11: …any other policy is handed on as it was (on-failure)"] = (
    r["error"] is None and _pol_is(r, "on-failure"))
# Not touched: a remove nobody can say anything about, with a stop in it.
r = start("ds_old", sibling=True, sibling_looping=True,
          refuse={"silent:rm", "dark:rm"}, sibling_policy="always",
          my_policy="no", prep=cut_log())
checks["C11: a remove with no answer and no answer about ds either keeps "
       "ds's own policy (I may be the only Docksentry)"] = (
    r["error"] is None and _pol_is(r, "always"))
# The note before the remove cannot be written (here: something that is
# no file sits at its path): the take-back goes on as before, with one log
# line, and still ends in the take-back sentence.
def _no_pending_file(data):
    os.mkdir(os.path.join(data, PENDING))


PENDING = single_instance.PENDING_NAME
r = start("ds_old", sibling=True, sibling_looping=True, full=True,
          prep=(cut_log(), _no_pending_file))
checks["C11: a note before the remove that cannot be written: the "
       "take-back goes on and is said"] = (
    r["error"] is None and took_back(r)
    and any(_ROLLED in m for m in r["told"]))
checks["C11: …with a log line that says it could not be left"] = (
    "Could not leave a note of the take-back before the remove" in r["out"])

# Item 2 on the stop path: a stop in a remove nobody could answer about
# writes the note first and hands over the policy second. Where the
# runtime refuses it (Podman 4.9) the note carries that, so the NEXT start
# does not give the `docker update` advice either.
r = start("ds_old", sibling=True, sibling_looping=True,
          refuse={"silent:rm", "dark:rm", "update"}, term_on="rm",
          my_policy="no", prep=cut_log())
_pn = r["note"]
checks["C11: a stop in a remove nobody can answer about, the policy "
       "refused: the note says so"] = (
    r["exit"] == 0 and safe(
        lambda: _pn["rolled_back"]["policy_refused"] is True
        and _pn["rolled_back"]["take_back_refused"] is True))
r = start("ds_old", sibling=False, full=True,
          prep=(no_marker, cut_log(), _note_as(_pn)))
checks["C11: …and the start that reads that note leaves the advice out"] = (
    r["error"] is None and any(_NOPOL_NOANS in m for m in r["told"])
    and not any("update --restart" in m for m in r["told"]))
r = start("ds_old", sibling=True, sibling_looping=True,
          refuse={"silent:rm", "dark:rm"}, term_on="rm",
          my_policy="no", prep=cut_log())
checks["C11, other way: the policy went through: the note does not say "
       "it was refused"] = (r["exit"] == 0 and safe(
    lambda: not r["note"]["rolled_back"].get("policy_refused")))

# A take-back that went through still hands over ds's own policy.
r = start("ds_old", sibling=True, sibling_looping=True,
          sibling_policy="unless-stopped", my_policy="no", prep=cut_log())
checks["C11: a take-back that went through hands over ds's own policy"] = (
    took_back(r) and _pol_is(r, "unless-stopped", "ds"))

# 2 — where the runtime refused the policy (Podman 4.9), the sentence
# leaves the `docker update --restart` advice out.
for _how, _ref, _plain, _nopol in (
        ("refused", {"rm", "update"}, "pair_take_back_refused",
         _NOPOL_REFD),
        ("not answered", {"silent:rm", "update"}, "pair_take_back_noanswer",
         _NOPOL_NOANS)):
    r = start("ds_old", sibling=True, sibling_looping=True, refuse=_ref,
              full=True, prep=cut_log())
    checks[f"C11: a remove {_how} and a runtime that refuses the policy: "
           f"the sentence has no restart-policy advice"] = (
        r["error"] is None and _nopol != _plain + "_nopolicy"
        and any(_nopol in m for m in r["told"])
        and not any("update --restart" in m for m in r["told"]))
    r = start("ds_old", sibling=True, sibling_looping=True,
              refuse=(_ref - {"update"}) | {"silent:update"}, full=True,
              prep=cut_log())
    checks[f"C11: a remove {_how} and a runtime that does not answer the "
           f"policy: the sentence has no restart-policy advice either"] = (
        r["error"] is None and any(_nopol in m for m in r["told"])
        and not any("update --restart" in m for m in r["told"]))
    r = start("ds_old", sibling=True, sibling_looping=True,
              refuse=_ref - {"update"}, full=True, prep=cut_log())
    checks[f"C11, other way: a remove {_how}, the policy went through: the "
           f"advice stays"] = (
        r["error"] is None and any("update --restart" in m
                                   for m in r["told"]))
_cj = {}
for _lang in LANGS:
    with open(os.path.join(APP, "lang", f"{_lang}.json"),
              encoding="utf-8") as f:
        _cj[_lang] = json.load(f)
for _lang in LANGS:
    for _k in ("pair_take_back_refused", "pair_take_back_noanswer"):
        _t = _cj[_lang].get(_k + "_nopolicy", "")
        checks[f"C11 {_lang}: {_k}_nopolicy names {{name}}, {{old}}, {{new}} "
               f"and has no restart-policy advice"] = (
            bool(_t) and all(x in _t for x in ("`{name}`", "`{old}`",
                                               "{new}"))
            and "docker update" not in _t and "`no`" not in _t
            and (_lang == "en" or _t != _cj["en"].get(_k + "_nopolicy")))
        # What the advice about the policy took with it must not be more
        # than that: a stopped `{old}` still needs its start after the
        # rename (should-fix batch).
        checks[f"C11 {_lang}: {_k}_nopolicy still says to start {{old}} "
               f"after the rename"] = "docker start {name}" in _t

# 3 — a new result removes an older note: nothing is said twice.
def _stale_note(data):
    with open(os.path.join(data, NOTE), "w", encoding="utf-8") as f:
        json.dump({"name": "ds", "or_name": "ds_old", "ts": time.time(),
                   "rolled_back": {"take_back_refused": True, "name": "ds",
                                   "old": "ds_old", "new": "v9.9.9",
                                   "noanswer": True}}, f)


for _how, _kw in (("refused", {"refuse": {"rm"}}), ("went through", {})):
    r = start("ds_old", sibling=True, sibling_looping=True, full=True,
              prep=(cut_log(), _stale_note), **_kw)
    checks[f"C11: a take-back that {_how} removes an older note of a "
           f"remove with no answer"] = (
        r["error"] is None and r["note"] is None)

# 4 — a note before the remove; a start finds what a kill left.
_who4 = {"discord_user": "4242"}


def _kill_then(first_kw, second_me, second_kw=None, prep2=None, **kw):
    """ds_old's take-back is killed (`first_kw` = refuse), the next start
    is `second_me` on the same containers and data."""
    d = tempfile.mkdtemp(prefix="c11_")
    try:
        r1 = start("ds_old", sibling=True, sibling_looping=True, full=True,
                   dir=d, refuse=first_kw,
                   prep=(cut_log(), history(CUR_ROW), asked(_who4),
                         no_marker), **kw)
        _before = set(os.listdir(d))
        r2 = start(second_me, full=True, dir=d,
                   cs=lambda data: r1["daemon"].c,
                   prep=prep2, **(second_kw or {}))
        r2["first"], r2["first_files"] = r1, _before
        return r2
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _finished(r2, renamed_by_second=True):
    d = r2["daemon"]
    return (r2["error"] is None and r2["exit"] is None
            and "ds" in d.c and d.c["ds"]["Id"] == OLD_ID
            and "ds_old" not in d.c
            and (r2["refused"] or {}).get("image_id") == "sha256:" + NEW_ID
            and safe(lambda: r2["history"][-1]["success"] is False)
            and PENDING not in r2["data"] and LOG not in r2["data"]
            and any(_ROLLED in m for m in r2["told"])
            and not updated(r2))


r1 = start("ds_old", sibling=True, sibling_looping=True, full=True,
           refuse={"before:rm"}, prep=(cut_log(), history(CUR_ROW)))
checks["C11: the remove is preceded by a note: ids of ds, mine, the "
       "reason, who asked"] = (
    r1.get("killed") is True and "ds" in r1["daemon"].c
    and PENDING in r1["data"])
_d = tempfile.mkdtemp(prefix="c11_")
r1 = start("ds_old", sibling=True, sibling_looping=True, full=True, dir=_d,
           refuse={"before:rm"}, prep=(cut_log(), asked(_who4)))
try:
    with open(os.path.join(_d, PENDING), encoding="utf-8") as f:
        _pn = json.load(f)
except (OSError, ValueError):
    _pn = {}
shutil.rmtree(_d, ignore_errors=True)
checks["C11: …what it names"] = (
    _pn.get("my_id") == OLD_ID and _pn.get("other_id") == NEW_ID
    and _pn.get("name") == "ds" and _pn.get("old") == "ds_old"
    and _pn.get("reply_to") == _who4
    and (_pn.get("note") or {}).get("reason") == "restarted"
    and (_pn.get("note") or {}).get("image_id") == "sha256:" + NEW_ID)
r = start("ds_old", sibling=True, sibling_looping=True, full=True,
          prep=cut_log())
checks["C11: a take-back that went through leaves no note"] = (
    took_back(r) and PENDING not in r["data"])
for _how, _ref in (("refused", {"rm"}), ("not answered, ds still there",
                                         {"silent:rm"})):
    r = start("ds_old", sibling=True, sibling_looping=True, refuse=_ref,
              full=True, prep=cut_log())
    checks[f"C11: a remove {_how} leaves no note (nothing was done)"] = (
        r["error"] is None and PENDING not in r["data"])
r = start("ds_old", sibling=True, sibling_looping=True,
          refuse={"silent:rm", "dark:rm"}, full=True, prep=cut_log())
checks["C11: …a remove nobody can say anything about leaves it for the "
       "next start"] = r["error"] is None and PENDING in r["data"]

# Killed between the remove and the rename: the next start as ds_old.
r2 = _kill_then({"after:rm"}, "ds_old")
checks["C11: killed between remove and rename, next start as ds_old: it "
       "gets its name, the image is left out, the row is rolled back, the "
       "take-back is said, no 'updated'"] = _finished(r2)
checks["C11: …the rename was by my id"] = any(
    a == ["rename", OLD_ID, "ds"] for a in r2["daemon"].calls)
r2 = _kill_then({"after:rm"}, "ds_old", my_policy="no",
                sibling_policy="unless-stopped")
checks["C11: …ds's own policy (unless-stopped) went to the container that "
       "runs as ds now"] = _finished(r2) and _pol_is(r2, "unless-stopped",
                                                    "ds")
checks["C11: …to who asked, privately"] = _private_to(r2, _ROLLED)
# Killed between the rename and the history write: the next start as ds.
r2 = _kill_then({"after:rename"}, "ds")
checks["C11: killed between rename and the history write, next start as "
       "ds: the rest is done once"] = _finished(r2)
checks["C11: …no second rename"] = not r2["daemon"].verbs("rename")
# Killed before the remove: ds is still there, nothing happened.
r2 = _kill_then({"before:rm"}, "ds_old")
checks["C11: killed before the remove: the note goes, the take-back runs "
       "as it always did"] = (
    r2["error"] is None and PENDING not in r2["data"]
    and "ds" in r2["daemon"].c and r2["daemon"].c["ds"]["Id"] == OLD_ID)
# A note that names another container is not mine.
def _other_pending(my_id):
    def prep(data):
        with open(os.path.join(data, PENDING), "w", encoding="utf-8") as f:
            json.dump({"my_id": my_id, "other_id": NEW_ID, "name": "ds",
                       "old": "ds_old", "ts": time.time(),
                       "policy": {"Name": "always"},
                       "note": {"version": "9.9.9", "reason": "restarted",
                                "image_id": "sha256:" + NEW_ID,
                                "image": "ghcr.io/x/docksentry:latest"}}, f)
    return prep


r = start("ds_old", sibling=False, full=True,
          prep=(cut_log(), _other_pending("99" * 32)))
checks["C11: a note with another container id is dropped, nothing done"] = (
    r["error"] is None and PENDING not in r["data"]
    and not r["daemon"].verbs("rename") and r["refused"] is None)
r = start("ds_old", sibling=True, sibling_running=True, full=True,
          prep=_other_pending(OLD_ID))
checks["C11: a note whose ds is still there: dropped, nothing done"] = (
    r["error"] is None and PENDING not in r["data"]
    and "never removed" in r["out"]
    and not r["daemon"].verbs("rename") and r["refused"] is None
    and "ds" in r["daemon"].c)
r = start("ds_old", sibling=False, full=True, refuse={f"inspect:{NEW_ID}"},
          prep=_other_pending(OLD_ID))
checks["C11: no answer about ds: the note stays for the next start, "
       "nothing done"] = (
    r["error"] is None and PENDING in r["data"]
    and not r["daemon"].verbs("rename") and r["refused"] is None)
r = start("ds_old", sibling=False, full=True,
          prep=(_other_pending(OLD_ID), cut_log()))
checks["C11: a note, ds gone, I am ds_old: finished once (the order before "
       "the helper-less 'alone as ds_old' rule)"] = (
    r["error"] is None and "ds" in r["daemon"].c
    and r["daemon"].c["ds"]["Id"] == OLD_ID and PENDING not in r["data"]
    and any(_ROLLED in m for m in r["told"]))
def _prep_line_of_mine(data):
    with open(os.path.join(data, LOG), "w", encoding="utf-8") as f:
        f.write(f"{selfupdate.HELPER_PREP_LINE} {OLD_ID} always\nds\n")


r = start("ds_old", sibling=False, full=True,
          prep=(_prep_line_of_mine, _other_pending(OLD_ID), history(CUR_ROW)))
checks["C11: …with the helper's prep line naming me, too: the take-back is "
       "finished, not 'did not happen' (it comes before the half-swap rule)"] = (
    r["error"] is None and "ds" in r["daemon"].c
    and any(_ROLLED in m for m in r["told"])
    and not any(EN0("selfupdate_cut_short_start", version=_version.VERSION,
                    name="ds") in m for m in r["told"])
    and safe(lambda: r["history"][-1]["success"] is False))


def _ds_of_another_id(data):
    cs = containers("ds_old", sibling=False, data=data)
    cs["ds"] = dict(cs["ds_old"], Id="77" * 32, running=True)
    return cs


r = start("ds_old", cs=_ds_of_another_id, full=True,
          prep=(_other_pending(OLD_ID), cut_log()))
checks["C11: a note, but another container holds the name ds now: dropped, "
       "nothing renamed, nothing refused"] = (
    r["error"] is None and PENDING not in r["data"]
    and not r["daemon"].verbs("rename") and r["refused"] is None)
r = start("ds_old", sibling=False, full=True, refuse={"rename"},
          prep=(_other_pending(OLD_ID), cut_log()))
checks["C11: …a rename that is refused is said as not renamed"] = (
    r["error"] is None and PENDING not in r["data"]
    and any(_unren in m for m in r["told"]))

# 5 — a private ask kept under my own id where the log has no id yet.
def _log_no_id(data):
    with open(os.path.join(data, LOG), "w", encoding="utf-8") as f:
        f.write(f"ds\n{WATCH}\n")


r = start("ds", sibling=False, helper=True, full=True,
          prep=(_log_no_id, asked(_who4)))
checks["C11: a fresh private ask, no id in the log yet, the helper runs: "
       "kept under my own container id"] = (
    r["error"] is None and (r["watch_reply"] or {}) == {
        "id": NEW_ID, "reply_to": _who4})
r = start("ds", sibling=False, helper=False, full=True,
          prep=(_log_no_id, asked(_who4)))
checks["C11: …no helper running: not kept (as before)"] = (
    r["error"] is None and r["watch_reply"] is None)
r = start("ds", sibling=False, helper=True, full=True,
          prep=(_log_no_id, asked(None)))
checks["C11: …no private ask: nothing kept"] = (
    r["error"] is None and r["watch_reply"] is None)

# 6 — 'settled' only after the log is really gone.
_d6 = tempfile.mkdtemp(prefix="c11_")
_cfg6 = types.SimpleNamespace(
    data_dir=_d6, selfupdate_helper_log=os.path.join(_d6, LOG))
cut_log()(_d6)
_up6 = lambda args, timeout=None, **kw: CP(  # noqa: E731
    0, "running 0 2026-12-03T00:00:00Z none\n")
_buf6 = io.StringIO()
os.chmod(_d6, 0o555)
try:
    with contextlib.redirect_stdout(_buf6):
        _l6 = Life()
        single_instance.CLOCK, single_instance.SLEEP = _l6.clock, _l6.sleep
        _settle(_cfg6, _l6.run, "ds", NEW_ID)
finally:
    single_instance.CLOCK = single_instance.SLEEP = None
    os.chmod(_d6, 0o755)
_out6 = _buf6.getvalue()
checks["C11: a read-only data directory: the log stays and I do not say "
       "it is settled"] = (
    os.path.exists(os.path.join(_d6, LOG)) and "it is settled" not in _out6)
cut_log()(_d6)
_buf6 = io.StringIO()
with contextlib.redirect_stdout(_buf6):
    _l6 = Life()
    single_instance.CLOCK, single_instance.SLEEP = _l6.clock, _l6.sleep
    try:
        _settle(_cfg6, _l6.run, "ds", NEW_ID)
    finally:
        single_instance.CLOCK = single_instance.SLEEP = None
checks["C11, other way: a log that can go: gone, and said"] = (
    not os.path.exists(os.path.join(_d6, LOG))
    and "it is settled" in _buf6.getvalue())
shutil.rmtree(_d6, ignore_errors=True)

# The pair thread's bounds are on the clock too: every look is a sleep and
# a question that may take its 10 s timeout, and counting the looks alone
# let a slow daemon hold it about three times as long as the log said.
# The dark phase counts from its own first look.
def _watch_drive(answers, ask_takes=0):
    """Run `_watch_on` with a fake clock; `answers` is what helper_running
    says, one per look (the last one for the rest)."""
    t = [0.0]
    seq = list(answers)
    looks = [0]

    def hr(name, run):
        looks[0] += 1
        t[0] += ask_takes
        return seq.pop(0) if len(seq) > 1 else seq[0]
    saved = selfupdate.helper_running
    selfupdate.helper_running = hr
    single_instance.CLOCK = lambda: t[0]
    single_instance.SLEEP = lambda n: t.__setitem__(0, t[0] + n)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            single_instance._watch_on(None, None, {}, "ds", None, None, None)
    finally:
        selfupdate.helper_running = saved
        single_instance.CLOCK = single_instance.SLEEP = None
    return t[0], looks[0], buf.getvalue()


_poll = int(selfupdate.WATCH_POLL)
_cap = 2 * selfupdate.HEALTH_WAIT_MAX
_most = _cap // _poll + 1
_t, _n, _o = _watch_drive([True], ask_takes=0)
checks["C4: a helper that runs and answers at once: stops asking at the "
       "count of looks"] = (
    "still runs" in _o and _t == _cap and _n <= _most)
_t, _n, _o = _watch_drive([True], ask_takes=15)
checks["C4: …a daemon that takes 15 s per answer: stops on the clock, "
       "within one look of 2 x HEALTH_WAIT_MAX"] = (
    "still runs" in _o and _cap <= _t < _cap + _poll + 15 and _n < _most)
_t, _n, _o = _watch_drive([None], ask_takes=10)
_dark = selfupdate.HEALTH_WAIT_MAX + 120
checks["C4: …no answer, each one taking its 10 s: gives up on the clock "
       "within one look of HEALTH_WAIT_MAX + 120 s, and says the time "
       "it really took"] = (
    "gave up" in _o and _dark <= _t < _dark + 2 * (_poll + 10)
    and f"after {_t:.0f} s" in _o)
_t, _n, _o = _watch_drive([True] * (_most - 20) + [None, None] + [True])
checks["C4: …one 'no answer' after a long time of 'runs' is not the end "
       "of it (the dark phase counts from its own first look)"] = (
    "gave up" not in _o and "still runs" in _o)
_t, _n, _o = _watch_drive([None] * 150 + [True] + [None] * 150 + [True])
checks["C4: …two dark phases of 150 looks with an answer between them: "
       "each counts from its own start"] = (
    "gave up" not in _o and "still runs" in _o)


bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
