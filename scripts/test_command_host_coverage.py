#!/usr/bin/env python3
"""Every container-touching Telegram command reaches every host (#2).

@famewolf, after the disk disaster: "take a pass across all the commands
and ensure they act on the appropriate host." We did — and the first
answer we gave ("only /checkimages was local-only") was WRONG: /logs and
/audit were local-only too, both lagging behind their already-host-aware
Discord twins. The lesson wasn't just the two commands; it was that a
completeness claim ("only X") was made from a heuristic instead of from
checking each command. This test IS that check, kept so the claim can
never rot again.

The rule it enforces: a command that resolves a container or reads its
runtime MUST route through the host family — the targets the
dispatcher hands it (`aim`, since D12) for the `@host` token, and a
per-host backend/checker/store for the action — never the bot's own local `self.backend` /
`self.checker` for a container operation. New commands that forget this
fail here, at the exact point the audit would otherwise have to be
redone by hand.
"""

import os
import sys

APP = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, APP)
import srcslice  # noqa: E402
import tgroutes  # noqa: E402
from telegram_bot import TelegramBot  # noqa: E402

checks = {}

# Per command, the methods that answer it. Since D9 `_handle_message`
# looks the command word up in a route table, so the dispatcher's lookup
# is asked (scripts/tgroutes.py): which route answers the bare command,
# `<cmd> web` and `<cmd> web @nas`. The host count no longer decides a
# route. The block of a command is the source of every method those
# routes name. A route naming a method that is not there is a FAIL line,
# not a silently empty body.
_ROUTES = tgroutes.routes(TelegramBot)


def _methods(cmd):
    names = []
    for text in (cmd, f"{cmd} web", f"{cmd} web @nas"):
        name = tgroutes.method_for(text, _ROUTES)
        if name is not None and name not in names:
            names.append(name)
    return names


blocks = {}

# Commands that operate on a specific container / a host's runtime, and
# therefore MUST be host-aware. (Instance-global commands — /settings,
# /backup, /selfupdate, /history's shared log, /help … — are excluded on
# purpose: they have no host dimension.)
# (/events and /history are excluded with the other instance-globals:
# both render a single shared log file — the monitor-events log, the
# update-history log — that has no per-host daemon dimension.)
HOST_COMMANDS = [
    "/status", "/check", "/update", "/updates", "/updateall",
    "/cleanup", "/checkimages", "/logs", "/audit",
    "/pin", "/unpin", "/autoupdate", "/cooldown", "/protect", "/note",
    "/trustrunning", "/askmajor", "/setlink", "/groups", "/stop",
]

# The markers that prove a block routes by host rather than assuming
# local. Any ONE of them present is enough — different commands use
# different members of the family.
ROUTERS = ("_resolve_targets", "aim.targets", "host_checkers",
           "_handle_callback", "_backend_for", "_checker_for",
           "_store_for", "self.hosts", "status_render.collect_overview")

for cmd in HOST_COMMANDS:
    blocks[cmd] = ""
    for name in _methods(cmd):
        body = srcslice.method_source(
            TelegramBot, name, label=f"telegram_bot.py: {cmd} → {name}")
        if body is not None:
            blocks[cmd] += "\n" + body

for cmd in HOST_COMMANDS:
    body = blocks.get(cmd, "")
    checks[f"{cmd} exists in the dispatcher"] = bool(body)
    routed = any(r in body for r in ROUTERS)
    checks[f"{cmd} routes by host, not local-only"] = routed

# The specific regression: /logs and /audit must act on the host's own
# backend, never the bot's. Stated as the intent rather than as one
# spelling of it — /logs hands `backend_for` to the shared core now, and
# a check that insisted on the old line would have failed the fix (#63).
for cmd in ("/logs", "/audit"):
    body = blocks.get(cmd, "")
    checks[f"{cmd} works through a per-host backend"] = (
        "_resolve_container(arg, backend=backend)" in body
        or "backend_for=self._backend_for" in body)
    checks[f"{cmd} reaches that host, not the bot's own"] = (
        "backend.run(" in body or "backend.logs(" in body
        or "container_flags." in body)
    # It must NOT fall back to the bot's own local backend for the action.
    # An empty body would pass this on a branch that is gone.
    checks[f"{cmd} does not act through self.backend"] = (
        bool(body)
        and "self.backend.run(" not in body and "self.backend.logs(" not in body)

# ── behavioural: /logs and /audit reach a remote container ───────────
import types

def make_bot(registry):
    b = TelegramBot.__new__(TelegramBot)
    b.hosts = registry
    b.config = types.SimpleNamespace()
    b.backend = registry[0].backend   # the bot's own = the local host's
    sent = []
    b.send_message = lambda m: sent.append(m)
    b._sent = sent
    return b

class Backend:
    def __init__(self, names, label):
        self._names = names
        self.name = label
    def run(self, argv, timeout=None):
        if argv[:1] == ["ps"]:
            return types.SimpleNamespace(
                returncode=0, stdout="\n".join(self._names), stderr="")
        if argv[:1] == ["inspect"]:
            return types.SimpleNamespace(
                returncode=0, stdout='[{"HostConfig":{},"Config":{}}]',
                stderr="")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    def logs(self, name, tail=30, timeout=None):
        return types.SimpleNamespace(
            returncode=0, stdout=f"log line from {name} on {self.name}",
            stderr="")

class Host:
    def __init__(self, name, backend, local=False):
        self.name = name
        self.backend = backend
        self.checker = types.SimpleNamespace(
            netns_target_name=lambda n: None,
            image_version_label=lambda i: "")
        self.is_local = local

class Registry(list):
    is_multi = True
    @property
    def local(self):
        return self[0]
    @property
    def names(self):
        return [h.name for h in self]
    def get(self, name):
        for h in self:
            if h.name == name.strip().lower():
                return h
        return None

local_be = Backend(["web", "docksentry"], "local")
remote_be = Backend(["llama-server"], "dock8520")
reg = Registry([Host("local", local_be, local=True),
                Host("dock8520", remote_be)])

# Through the real dispatcher, not a hand-built loop over the hosts: the
# sweep a test writes itself proves only that the test can sweep. Until
# W3 this drove `_resolve_container` host by host, the way the branches
# used to; no command does that across hosts any more (/logs and /audit
# hand `backend_for` to container_flags, #63), so the old loop guarded a
# path nothing walked.
bot = make_bot(reg)
from i18n import get_translator
bot.t = get_translator("en")
bot.bot_username = "docksentry_test_bot"
bot._check_auth = lambda chat_id, user_id, kind="message": True

def dispatch(text):
    """What `text` answered; a raise is an answer too, so a broken route
    turns the checks below red instead of ending the run here."""
    bot._sent.clear()
    try:
        bot._handle_message({"text": text, "from": {"id": 1},
                             "chat": {"id": 1}}, None, None)
    except Exception as e:                          # noqa: BLE001
        bot._sent.append(f"RAISED {type(e).__name__}: {e}")
    return "\n".join(bot._sent)

# A container that lives only on the remote host: its logs come from that
# host's backend and the reply says which host.
out = dispatch("/logs llama-server")
checks["/logs llama-server reads the remote host's logs"] = (
    "log line from llama-server on dock8520" in out)
checks["…and tags the reply with that host"] = "@dock8520" in out

# A local-only container is read on local, not claimed on the remote.
out = dispatch("/logs web")
checks["/logs web reads the local host's logs"] = (
    "log line from web on local" in out)
checks["…and is not tagged with the remote host"] = "@dock8520" not in out

# /audit finds the remote-only container and names its host.
out = dispatch("/audit llama-server")
checks["/audit llama-server audits it on the remote host"] = (
    "`llama-server`" in out and "@dock8520" in out
    and "not found" not in out)
out = dispatch("/audit web")
checks["/audit web audits it on local"] = (
    "`web`" in out and "@dock8520" not in out and "not found" not in out)

# ── every declared host command reaches the host it is aimed at ──────
# Driven through the real `_handle_message` on T2's world
# (test_telegram_dispatch_matrix: five hosts with real Config, stores and
# engine; only the container CLI and the Telegram transport stood in). The
# list of commands is the declaration, not a list kept here: whatever
# commands.COMMANDS gives a targeting other than "none" is driven, aimed
# once at `nas` and once at `local`. Mostly the proof is the CLI that was
# asked — nas's for the first, not for the second. Three commands read
# stored state and ask no CLI at all; for them it is what came back.
import commands  # noqa: E402
import test_telegram_dispatch_matrix as t2  # noqa: E402

DECLARED = ["/" + c.name for c in commands.COMMANDS if c.targeting != "none"]
# /start and /restart <name> are answered by the lifecycle method the
# /stop block above already reads.
checks["the declared host commands are the ones this audit reads"] = (
    sorted(DECLARED) == sorted(set(HOST_COMMANDS) | {"/start", "/restart"}))

#: The forms that are not `<cmd> media @nas` / `<cmd> web @local`
#: (`media` lives on nas only, `web` on both). /updateall takes a host
#: and nothing else.
AIMED = {"/updateall": (" @nas", " @local")}
STATE_ONLY = ("/updates", "/groups", "/unpin")


def _row(text):
    rec, esc = t2.run_row("multi", text)
    return rec, rec["raised"] is None and not esc


for cmd in DECLARED:
    if cmd in STATE_ONLY:
        continue
    at_nas, at_local = AIMED.get(cmd, (" media @nas", " web @local"))
    rec, clean = _row(cmd + at_nas)
    checks[f"{cmd}{at_nas} asks nas's CLI"] = clean and "nas" in rec["hosts"]
    rec, clean = _row(cmd + at_local)
    checks[f"{cmd}{at_local} asks local's CLI, not nas's"] = (
        clean and "local" in rec["hosts"] and "nas" not in rec["hosts"])

# /updates lists what is pending on the host it names.
rec, clean = _row("/updates @nas")
checks["/updates @nas lists nas's pending update"] = (
    clean and any("`web` @nas" in o for o in rec["out"]))
rec, clean = _row("/updates @local")
checks["/updates @local lists local's, not nas's"] = (
    clean and any("`web`" in o for o in rec["out"])
    and not any("@nas" in o for o in rec["out"]))

# /groups answers for the host it names: the one reply is that host's own
# entry in the bare /groups sweep (local's is the untagged one). T2's world
# has no groups, and every host's empty list reads the same apart from the
# tag — so a reply built from the wrong host's store would still match.
# Here nas and local each get a group of their own (only for these rows;
# T2's table is built without it), and each reply has to name its host's
# group and not the other's.
_t2_build = t2.build


def _build_with_groups(setup):
    built = _t2_build(setup)
    bot = built[0]
    bot._store_for("nas").save_group("g-nas", "nasgroup", ["media"])
    bot._store_for(None).save_group("g-local", "localgroup", ["web"])
    return built


t2.build = _build_with_groups
try:
    rec, clean = _row("/groups")
    sweep = rec["out"] if clean else []
    rec_nas, clean_nas = _row("/groups @nas")
    rec_local, clean_local = _row("/groups @local")
finally:
    t2.build = _t2_build
nas_list = [o for o in sweep if o.endswith(" @nas")]
local_list = [o for o in sweep if "@" not in o]
checks["the /groups sweep shows each host its own group"] = (
    len(nas_list) == 1 and "`nasgroup`" in nas_list[0]
    and "`localgroup`" not in nas_list[0]
    and len(local_list) == 1 and "`localgroup`" in local_list[0]
    and "`nasgroup`" not in local_list[0])
checks["/groups @nas answers for nas"] = (
    clean_nas and len(nas_list) == 1 and rec_nas["out"] == nas_list)
checks["/groups @local answers for local, not nas"] = (
    clean_local and len(local_list) == 1 and rec_local["out"] == local_list)

# /unpin takes the pin off the host it names: pinned on nas, an unpin
# aimed at nas finds it and one aimed at local does not. Bare `/pin`
# lists the pins (`/pinned` did too until D9; it is no command of ours).
recs, esc = t2.run_seq("multi", ["/pin web @nas", "/unpin web @nas"])
checks["/unpin web @nas takes off the pin nas holds"] = (
    not esc and all(r["raised"] is None for r in recs)
    and any("unpinned" in o and o.endswith("@nas") for o in recs[1]["out"]))
recs, esc = t2.run_seq("multi",
                      ["/pin web @nas", "/unpin web @local", "/pin"])
checks["/unpin web @local leaves nas's pin alone"] = (
    not esc and all(r["raised"] is None for r in recs)
    and recs[1]["out"] == ["📌 `web` is not pinned."]
    and any("`web` @nas" in o for o in recs[2]["out"]))

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
