#!/usr/bin/env python3
"""Every Discord write command can be aimed at a host.

`/note`, `/trustrunning`, `/askmajor` and `/setlink` read
`opts.get("host")` and handed it to the core exactly like their
siblings — but none of them REGISTERED a `host` option, so the value was
always None and the command was permanently local. On a multi-host
install there was no way to put a note on the NAS from Discord, and
nothing said so.

That is Issue #2's shape, and it survived the whole core extraction
because the only host-coverage test in the suite
(`test_command_host_coverage.py`) reads `telegram_bot.py` and nothing
else. Half a parity check catches half the drift.

So: the option table is checked against the declarations, both
directions. A command declared to reach hosts must offer the option (three
listed exceptions), and a command that offers it must be declared to
reach hosts — an option nobody consults is worse than none, because it
looks like it works. Since D13 the dispatcher resolves the option by the
declaration and hands the handler the hosts; that is checked on the real
`_dispatch`, and that every handler acts on what it is handed.
"""
import ast
import os
import sys

APP = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, APP)
import discord_bot as D  # noqa: E402

checks = {}
opts_of = {c["name"]: {o["name"] for o in c.get("options", ())}
           for c in D.COMMANDS}
checks["the command table was read"] = len(opts_of) >= 30

# Commands that change per-container or per-host state. Instance-global
# ones (/settings, /backup, /help …) have no host dimension and are not
# listed on purpose. /cleanup isn't listed either: it does offer a host
# option, but without one it cleans every host (all_default), so "can be
# aimed at a host" isn't what matters for it. The option-vs-declaration
# check below covers it, the host walk is test_cleanup_shared's.
WRITES = ["pin", "unpin", "autoupdate", "protect", "trustrunning",
          "askmajor", "cooldown", "note", "setlink",
          "stop", "start", "restart", "update", "updateall"]

for cmd in WRITES:
    checks[f"/{cmd} exists"] = cmd in opts_of
    checks[f"/{cmd} can be aimed at a host"] = "host" in opts_of.get(cmd, ())

# …and the host it names is the one acted on. Since D13 that is the
# dispatcher's job: it reads the declaration in commands.py, resolves the
# `host` option once by the declared targeting mode, and hands the
# handler an `Aim`. Checked from the declaration, through the dispatch
# table (`DiscordBot._HANDLERS`), on the real `_dispatch`.
import inspect  # noqa: E402
import commands  # noqa: E402

src = open(os.path.join(APP, "discord_bot.py"), encoding="utf-8").read()
tree = ast.parse(src)
methods = {}
for node in ast.walk(tree):
    if isinstance(node, ast.ClassDef) and node.name == "DiscordBot":
        for item in node.body:
            if isinstance(item, ast.FunctionDef):
                methods[item.name] = item

_TABLE = getattr(D.DiscordBot, "_HANDLERS", None)
if not isinstance(_TABLE, dict):
    print("  → DiscordBot._HANDLERS is missing or not a table")
    _TABLE = {}
checks["every write command is in the dispatch table"] = (
    all(cmd in _TABLE for cmd in WRITES))
DECL = {c.name: c for c in commands.COMMANDS}
REACHING = sorted(n for n, c in DECL.items() if c.targeting != "none")
checks["the declarations were read"] = len(REACHING) >= 20

#: Declared to reach hosts, and no `host` option on Discord — measured,
#: listed so the set can only change on purpose. /updates lists the whole
#: pending file and /groups every host's groups; Telegram narrows both
#: with @host. /audit was the third until D14 gave it the option.
NO_HOST_OPTION = {"updates", "groups"}
_without = {n for n in REACHING if "host" not in opts_of.get(n, ())}
checks["every command that reaches hosts offers a host option, "
       "but /updates and /groups"] = _without == NO_HOST_OPTION
if _without != NO_HOST_OPTION:
    print(f"  → reaching hosts without a host option: {sorted(_without)}")
# The other direction: an option offered for a command whose declaration
# reaches no host is an option nobody consults, and it looks like it
# works.
_ignored = sorted(n for n, o in opts_of.items()
                  if "host" in o and getattr(DECL.get(n), "targeting",
                                             "none") == "none")
checks["no command offers a host option its declaration ignores"] = (
    _ignored == [])
if _ignored:
    print("  ignoriert:", "; ".join(_ignored))


def _takes_aim(meth):
    fn = getattr(D.DiscordBot, meth, None)
    if fn is None:
        return None
    p = inspect.signature(fn).parameters.get("aim")
    return p is not None and p.kind is p.KEYWORD_ONLY


def _reads_aim(meth):
    """The body uses `aim.<field>` — in code, not in a comment."""
    node = methods.get(meth)
    return node is not None and any(
        isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
        and n.value.id == "aim" for n in ast.walk(node))


#: Takes the aim and leaves it unread, with the reason next to it.
AIM_UNREAD = {"_cmd_updates"}
for name in sorted(_TABLE):
    meth = _TABLE[name].method
    reaching = name in REACHING
    checks[f"/{name} → {meth} "
           f"{'takes the aim' if reaching else 'takes no aim'}"] = (
        _takes_aim(meth) is reaching)
    if reaching:
        checks[f"/{name} → {meth} "
               f"{'leaves it unread, as listed' if meth in AIM_UNREAD else 'acts on it'}"] = (
            _reads_aim(meth) is (meth not in AIM_UNREAD))

# Nobody but the dispatcher picks hosts for a command: the old per-handler
# resolvers are gone, and `_targets` (the one place) is called from
# `_aim_for` and from autocomplete, which is not a command.
_callers = sorted(m for m, node in methods.items() for n in ast.walk(node)
                  if isinstance(n, ast.Attribute) and n.attr == "_targets"
                  and isinstance(n.value, ast.Name) and n.value.id == "self")
checks["hosts are picked in _aim_for (and autocomplete) only"] = (
    sorted(set(_callers)) == ["_aim_for", "_container_names"])
checks["…and the per-handler resolvers are gone"] = not [
    m for m in ("_hosts_for", "_write_hosts_for")
    if m in methods or f"self.{m}(" in src]
# The confirmation buttons re-resolve through the same door.
for _press, _cmd in (("_do_stop", "stop"), ("_do_updateall", "updateall")):
    _node = methods.get(_press)
    checks[f"{_press} picks its hosts as /{_cmd} does"] = (
        _node is not None and any(
            isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr == "_aim_for" and n.args
            and isinstance(n.args[0], ast.Constant)
            and n.args[0].value == _cmd for n in ast.walk(_node)))

# On the real `_dispatch`: the handler gets exactly the aim the
# declaration gives, and a command that reaches no host gets none. Only
# the answering method is a recorder here — what is checked is what the
# dispatcher hands it.
import types as _t  # noqa: E402
from hosts import HostRegistry, ManagedHost  # noqa: E402

_reg = HostRegistry([ManagedHost("local", None, None, None, is_local=True),
                     ManagedHost("nas", None, None, None)])
for name in sorted(_TABLE):
    for _opts in ({}, {"host": "nas"}, {"host": "zzz"}, {"host": "all"},
                  {"container": "web"}, {"container": "web", "host": "nas"}):
        _bot = D.DiscordBot.__new__(D.DiscordBot)
        _bot.hosts = _reg
        _bot.audit = None
        _bot.config = _t.SimpleNamespace(language="en")
        _got = []
        _entry = _TABLE[name]
        for _m in {_entry.method, _entry.no_container} - {None}:
            setattr(_bot, _m, (lambda m: lambda *a, **k: _got.append(
                (m, k)) or "ok")(_m))
        try:
            _bot._dispatch({"data": {"name": name, "options": [
                {"name": k, "value": v} for k, v in _opts.items()]}})
        except Exception as e:  # noqa: BLE001 — a FAIL line, not a traceback
            _got.append(("raised", repr(e)))
        # The bare /restart only with no host either (B2): a host and no
        # container goes to the handler, with its aim.
        _want_m = (_entry.no_container
                   if _entry.no_container and not _opts.get("container")
                   and not (_opts.get("host") or "").strip()
                   else _entry.method)
        _aim_for = getattr(_bot, "_aim_for", None)
        if _want_m != _entry.method:
            _aim = None
        elif _aim_for is None:
            _aim = ("no _aim_for",)
        else:
            try:
                _aim = _aim_for(name, _opts)
            except Exception as e:  # noqa: BLE001 — a FAIL line
                _aim = ("raised", repr(e))
        _kw = dict(_entry.fixed)
        if _aim is not None:
            _kw["aim"] = _aim
        checks[f"_dispatch /{name} {_opts}: the handler gets "
               f"{'the declared aim' if _aim is not None else 'no aim'}"] = (
            _got == [(_want_m, _kw)])

# ── list mode: "which of mine have this set?" ────────────────────────
# Telegram answered that for every flag command; Discord answered it for
# none of them, because the `container` option was mandatory. The core
# has handled `partial=None` since the flags moved into it — only the
# schema stood in the way.
LISTS = ["pin", "autoupdate", "protect", "trustrunning", "askmajor",
         "cooldown"]
for cmd in LISTS:
    _spec = next((c for c in D.COMMANDS if c["name"] == cmd), None)
    checks[f"/{cmd} is a Discord command"] = _spec is not None
    required = {o["name"] for o in (_spec or {}).get("options", ())
                if o.get("required")}
    checks[f"/{cmd} can be asked with no container"] = (
        _spec is not None and "container" not in required)

# `/unpin` is the exception, and on purpose: its spec carries no list
# keys, so the core would answer with an empty message — and the list it
# would show is the one `/pin` already shows.
_unpin = next((c for c in D.COMMANDS if c["name"] == "unpin"), None)
checks["/unpin is a Discord command"] = _unpin is not None
unpin_req = {o["name"] for o in (_unpin or {}).get("options", ())
             if o.get("required")}
checks["/unpin still needs a container"] = "container" in unpin_req
import container_flags as _cf  # noqa: E402
checks["…because its spec has no list keys"] = (
    _cf.FLAGS["unpin"].k_list is None and _cf.FLAGS["unpin"].k_empty is None)

# Behaviourally: an empty list and a filled one, through the real handler.
import types as _types  # noqa: E402


class _Store:
    def __init__(self):
        self.pinned = ["nginx"]
        self.auto = []

    def get_pinned(self):
        return list(self.pinned)

    def get_autoupdate(self):
        return list(self.auto)


class _Backend:
    def run(self, argv, timeout=None):
        return _types.SimpleNamespace(returncode=0, stdout="nginx\n",
                                      stderr="")


_bot = D.DiscordBot.__new__(D.DiscordBot)
_bot.config = _types.SimpleNamespace(language="en")
_bot.hosts = None
_bot._store_for = lambda h: _Store()
_bot._backend_for = lambda h: _Backend()
_bot._clip = lambda x: x
_Aim = getattr(D, "Aim", None)
_one = _Aim([None], None) if _Aim else None


def _say(fn, *a, **k):
    try:
        return fn(*a, **k)
    except Exception as e:  # noqa: BLE001 — a FAIL line, not a traceback
        return f"raised {e!r}"


out = _say(_bot._cmd_pin, {}, remove=False, aim=_one)
checks["/pin with no container lists what is pinned"] = (
    "nginx" in out and "raised" not in out)
checks["…and an empty list says so rather than nothing"] = (
    len(_say(_bot._cmd_autoupdate, {}, aim=_one).strip()) > 5
    and "raised" not in _say(_bot._cmd_autoupdate, {}, aim=_one))

# The usage lines those commands used to answer with are gone from every
# language, not just from en — a key nothing reaches is a key that rots.
import glob as _glob  # noqa: E402
import json as _json  # noqa: E402
_langs = sorted(_glob.glob(os.path.join(APP, "lang", "*.json")))
checks["all 16 languages are checked"] = len(_langs) == 16
_left = [os.path.basename(f) for f in _langs
         for d in [_json.load(open(f, encoding="utf-8"))]
         if any(k in d for k in ("chan_usage_pin", "chan_usage_autoupdate",
                                 "chan_usage_protect"))]
checks["the usage keys they replaced are gone everywhere"] = _left == []

# The same number, the same words. Discord divided by 1024 and Telegram
# by 1000, so one measurement read as "214 MB" in one chat and "224 MB"
# in the other.
from update_checker import UpdateChecker  # noqa: E402
sizes = [0, 1, 999, 1_000, 8_534_000, 224_000_000, 1_500_000_000, 9 << 40]
checks["both chats format a size identically"] = all(
    D.DiscordBot._human_size(n) == UpdateChecker._human_bytes(n)
    for n in sizes)

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
