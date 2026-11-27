#!/usr/bin/env python3
"""Which hosts a command acts on is decided once, in the core (#7).

The rule is one sentence: a command that only LOOKS defaults to every
host, one that CHANGES something stays on the local host unless it is
aimed. It lived twice — `container_flags.targets_for_write` (writes,
used by Discord) and `TelegramBot._resolve_targets`, which made the same
decision for both halves itself. Two copies of one rule drift; the
multi-host pass already shipped five bugs of that shape.

Now `container_flags.targets_for(mode, registry, token)` decides, with
`targets_for_read` / `targets_for_write` as the names the call sites
read, and Telegram only translates: it parses `@host` out of the text
and renders the fatal Reply in its own language.

What this pins, over tokens {None, nas, NAS, @all, typo} × {read, write}
× registry {none, one host, three hosts}, against a real `HostRegistry`:

  * the core's answer on every cell, written out by hand;
  * Telegram's `_resolve_targets` gives the same targets and the same
    error on multi — `None` instead of `[]` for "no targets", as the
    `targets or [None]` call sites expect;
  * on a single-host install `_resolve_targets` returns the argument
    text byte for byte (an `@nas` token and double spaces kept) and
    never parses it: that early return is what keeps one-host installs
    on their pre-#7 path;
  * `_resolve_targets` keeps no private copy of the rule;
  * Discord's `_targets` (`_hosts_for` / `_write_hosts_for` before D13)
    gives the core's targets on multi for every spelling of the `host`
    option, `all` included (A2: reads used to answer 'unknown host' to
    it), with None for an unknown host; on one host a read keeps its own
    path and `all` stays unknown there; autocomplete with `host: all`
    asks the local host only.

Since D12 Telegram's dispatcher picks the hosts, not each command: it
reads the command's declared `targeting` (commands.py) and hands the
command an aim (`TelegramBot._word_aim` → `_aim`). Pinned on top:

  * the six declared modes in the core, each cell, `stays_local` with
    them;
  * per command that picks hosts, eleven argument forms on multi: what
    the old code asked for (its own `write=`, `_flag_targets`, the hint
    from `_host_hint`), written out by hand and checked against the old
    resolvers, gives the same as the declared mode through `_aim` and
    through the dispatcher's `_word_aim`; a word that picks none gets no
    aim, an alias aims as its command;
  * on one host the dispatcher never parses and passes the argument as
    typed.

Since D13 Discord's dispatcher does the same (`DiscordBot._aim_for`):
per command that reaches hosts, every option spelling with and without
a container, on multi, one host and no registry, gives what that
command's handler resolved before (a hand table, `OLD_DC`); a command
that reaches none gets no aim, and one without a `host` option on
Discord is never aimed by one.

`--app DIR` runs it against another tree's app/ (that is how the
Telegram half was measured on main before the core function existed,
and the D12 half on core-split just before D12: the hand table green,
everything that needs `_aim` red).
"""
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def _app_dir():
    if "--app" in sys.argv:
        return os.path.abspath(sys.argv[sys.argv.index("--app") + 1])
    return os.path.join(ROOT, "app")


APP = _app_dir()
sys.path.insert(0, APP)
sys.path.insert(0, HERE)

import container_flags as cf                       # noqa: E402
import hosts                                       # noqa: E402
import srcslice                                    # noqa: E402
import telegram_bot                                # noqa: E402
from hosts import ALL_HOSTS, HostRegistry, ManagedHost   # noqa: E402

checks = {}


def host(name, is_local=False):
    return ManagedHost(name, None, None, None, is_local=is_local)


LOCAL, NAS, PVE = host("local", is_local=True), host("nas"), host("pve1")
REGISTRIES = {
    "none": None,
    "one": HostRegistry([host("local", is_local=True)]),
    "multi": HostRegistry([LOCAL, NAS, PVE]),
}
TOKENS = (None, "nas", "NAS", ALL_HOSTS, "typo")
MODES = ("read", "write")
UNKNOWN = ("host_unknown", {"name": "typo",
                            "hosts": "`local`, `nas`, `pve1`"})

#: The multi-host answer, by hand: (targets, fatal (key, params) or None).
EXPECTED_MULTI = {
    ("read", None): ([LOCAL, NAS, PVE], None),
    ("write", None): ([LOCAL], None),
    ("read", "nas"): ([NAS], None),
    ("write", "nas"): ([NAS], None),
    ("read", "NAS"): ([NAS], None),
    ("write", "NAS"): ([NAS], None),
    ("read", ALL_HOSTS): ([LOCAL, NAS, PVE], None),
    ("write", ALL_HOSTS): ([LOCAL, NAS, PVE], None),
    ("read", "typo"): ([], UNKNOWN),
    ("write", "typo"): ([], UNKNOWN),
}


def tok_label(tok):
    return {None: "no host", ALL_HOSTS: "@all"}.get(tok, f"@{tok}")


def call(fn, *args, **kw):
    """The result, or ('raised', repr) — a FAIL line, never a traceback."""
    if fn is None:
        return ("missing",)
    try:
        return fn(*args, **kw)
    except Exception as e:                          # noqa: BLE001
        return ("raised", repr(e))


def fatal_view(reply):
    if reply is None:
        return None
    if getattr(reply, "ok", True) is not False:
        return ("not marked ok=False", reply)
    return (reply.key, dict(reply.params))


def core_view(result):
    if not (isinstance(result, tuple) and len(result) == 2):
        return result
    targets, fatal = result
    return (list(targets) if isinstance(targets, list) else targets,
            fatal_view(fatal))


def render(key, **params):
    """Stand-in for TelegramBot.t: what was asked for, exactly."""
    return f"{key}|{sorted(params.items())}"


def bot_on(registry):
    bot = telegram_bot.TelegramBot.__new__(telegram_bot.TelegramBot)
    bot.hosts = registry
    bot.t = render
    return bot


read_fn = getattr(cf, "targets_for_read", None)
write_fn = getattr(cf, "targets_for_write", None)
shared_fn = getattr(cf, "targets_for", None)
by_mode = {"read": read_fn, "write": write_fn}
checks["container_flags.targets_for_read exists"] = read_fn is not None
checks["container_flags.targets_for exists"] = shared_fn is not None

# ── the core, every cell ──────────────────────────────────────────────
for setup, registry in REGISTRIES.items():
    for mode in MODES:
        for tok in TOKENS:
            cell = f"{setup}/{mode}/{tok_label(tok)}"
            got = core_view(call(by_mode[mode], registry, tok))
            if setup == "multi":
                want = EXPECTED_MULTI[(mode, tok)]
            else:
                # One host: nothing to route, every token walks the
                # pseudo-host — even a typo, as before.
                want = ([None], None)
            names = [getattr(h, "name", h) for h in want[0]]
            checks[f"core {cell} → {want[1][0] if want[1] else names}"] = (
                got == want)
            checks[f"core {cell}: targets_for(mode) answers the same"] = (
                core_view(call(shared_fn, mode, registry, tok)) == got)

checks["core: an unknown mode is refused, not read as a write"] = (
    call(shared_fn, "wirte", REGISTRIES["multi"], None)[0] == "raised")
_fresh = call(read_fn, REGISTRIES["multi"], None)
checks["core: a read hands back a list of its own, not the registry's"] = (
    isinstance(_fresh, tuple) and len(_fresh) == 2
    and isinstance(_fresh[0], list)
    and _fresh[0] is not REGISTRIES["multi"].hosts)

# ── D12: every declared mode, in the core ─────────────────────────────
# commands.py declares six modes; "none" picks no host and never gets
# here, the other five are the core's (D14 dropped "read_no_option",
# which only /audit had and which was a read). Each is a read or a write by its
# no-host default; "list_read_else_write" is a read while it lists
# (`listing=True`, nothing named) and a write once a container is.
import commands as _commands                      # noqa: E402

checks["D12 core: the modes are the declared ones but none"] = (
    tuple(getattr(cf, "TARGET_MODES", ())) == tuple(
        m for m in _commands.TARGETING_MODES if m != "none"))
_ALL3, _LOC = ["local", "nas", "pve1"], ["local"]
#: mode → (no host, nothing named), (no host, a container named)
D12_CORE = {
    "read": (_ALL3, _ALL3), "write": (_LOC, _LOC),
    "list_read_else_write": (_ALL3, _LOC), "write_strict": (_LOC, _LOC),
    "all_default": (_ALL3, _ALL3),
}
_stays = getattr(cf, "stays_local", None)
for mode, (listed, named) in D12_CORE.items():
    for listing, want in ((True, listed), (False, named)):
        what = "nothing named" if listing else "a container named"
        got = call(shared_fn, mode, REGISTRIES["multi"], None,
                   listing=listing)
        checks[f"D12 core {mode}, no host, {what} → {want}"] = (
            isinstance(got, tuple) and len(got) == 2 and got[1] is None
            and [h.name for h in got[0]] == want)
        checks[f"D12 core {mode}, {what}: stays_local says "
               f"{want == _LOC}"] = (
            call(_stays, mode, listing) is (want == _LOC))
        for tok in ("nas", ALL_HOSTS, "typo"):
            checks[f"D12 core {mode}, {tok_label(tok)}, {what}: as a "
                   f"read"] = (
                core_view(call(shared_fn, mode, REGISTRIES["multi"], tok,
                               listing=listing))
                == EXPECTED_MULTI[("read", tok)])
        for setup in ("none", "one"):
            checks[f"D12 core {mode} on {setup}, {what}: the pseudo-host"] = (
                call(shared_fn, mode, REGISTRIES[setup], "nas",
                     listing=listing) == ([None], None))
checks["D12 core: stays_local refuses an unknown mode"] = all(
    isinstance(r, tuple) and r[:1] == ("raised",)
    for r in (call(_stays, "none"), call(_stays, "wirte")))

# ── Telegram on multi: same targets, same error ───────────────────────
TEXT = {None: "web", "nas": "web @nas", "NAS": "web @NAS",
        ALL_HOSTS: "web @all", "typo": "web @typo"}
bot = bot_on(REGISTRIES["multi"])
for mode in MODES:
    for tok in TOKENS:
        cell = f"multi/{mode}/{tok_label(tok)}"
        got = call(bot._resolve_targets, TEXT[tok], write=(mode == "write"))
        targets, fatal = EXPECTED_MULTI[(mode, tok)]
        want = ("web", targets or None,
                render(fatal[0], **fatal[1]) if fatal else None)
        checks[f"TG {cell}: matches the table"] = got == want
        core = call(by_mode[mode], REGISTRIES["multi"], tok)
        if isinstance(core, tuple) and len(core) == 2 and isinstance(got, tuple):
            c_targets, c_fatal = core
            same = (got[1] == (c_targets or None) and got[2] == (
                render(c_fatal.key, **c_fatal.params) if c_fatal else None))
        else:
            same = False
        checks[f"TG {cell}: same (targets, error) as the core"] = same

# ── Telegram on one host: untouched, never parsed ─────────────────────
parsed = []
_real_split = hosts.split_host_target


def _counting_split(text):
    parsed.append(text)
    return _real_split(text)


RAW = ("web  @nas", "  web @NAS  ", "web\t@all", "web  @typo ", "web", "")
hosts.split_host_target = _counting_split
try:
    for setup in ("none", "one"):
        bot = bot_on(REGISTRIES[setup])
        for mode in MODES:
            for raw in RAW:
                got = call(bot._resolve_targets, raw, write=(mode == "write"))
                checks[f"TG {setup}/{mode} {raw!r}: text byte-identical, "
                       f"no targets, no error"] = (
                    isinstance(got, tuple) and len(got) == 3
                    and got[0] is raw and got[1] is None and got[2] is None)
finally:
    hosts.split_host_target = _real_split
checks["TG single host: the @-token is never parsed"] = parsed == []

# ── and Telegram keeps no private copy of the rule ────────────────────
# Since D12 the parsing lives in `_aim`, which the dispatcher and
# `_resolve_targets` (the stop button's re-check) both go through.
body = srcslice.method_source(telegram_bot.TelegramBot, "_aim")
checks["TG _aim routes through container_flags.targets_for"] = (
    body is not None and "container_flags.targets_for(" in body)
checks["TG _aim does not resolve hosts itself"] = (
    body is not None and ".hosts.get(" not in body
    and "list(self.hosts)" not in body and "self.hosts.local" not in body
    and "ALL_HOSTS" not in body)
checks["TG _aim returns early on one host, before parsing"] = (
    srcslice.in_order(body, "if not self._multi():",
                      "return Aim(arg_text, None, False, None)",
                      "split_host_target("))
_rt = srcslice.method_source(telegram_bot.TelegramBot, "_resolve_targets")
checks["TG _resolve_targets is `_aim` for a plain read or write"] = (
    _rt is not None and "self._aim(" in _rt
    and "split_host_target" not in _rt and "targets_for" not in _rt)

# ── D12: Telegram's dispatcher aims by the declaration ────────────────
# Before D12 every command resolved its own hosts — `_resolve_targets`
# with its own `write=`, `_state_targets`, `_flag_targets` — and the
# declaration in commands.py was read by nobody. Now the dispatcher reads
# the command's `targeting` and hands the command an aim (arg, targets,
# defaulted_to_local, error). What each command asked for before, read
# off the handlers at b0ff731 by hand:
#
#   read   `_resolve_targets(..., write=False)`
#   write  `_resolve_targets(..., write=True)` or `_state_targets`, and
#          the local-only hint (`_host_hint`) whenever no host was named
#   flag   `_flag_targets`: a read while no container is named, a write
#          with the hint once one is
import commands                                    # noqa: E402

OLD_TG = {
    "status": "read", "check": "read", "updates": "read",
    "cleanup": "read", "checkimages": "read", "groups": "read",
    "audit": "read", "logs": "read",
    "update": "write", "start": "write", "stop": "write",
    "restart": "write", "updateall": "write",
    "unpin": "write", "note": "write", "setlink": "write",
    "pin": "flag", "autoupdate": "flag", "cooldown": "flag",
    "protect": "flag", "trustrunning": "flag", "askmajor": "flag",
}
_declared = {c.name: c.targeting for c in commands.COMMANDS}
checks["D12 the commands that pick hosts are the ones that did"] = (
    {n for n, m in _declared.items() if m != "none"} == set(OLD_TG))

#: Argument text → (token, a container named).
D12_ARGS = {"": (None, False), "web": (None, True), "@nas": ("nas", False),
            "web @nas": ("nas", True), "@NAS web": ("NAS", True),
            "@all": (ALL_HOSTS, False), "web @all": (ALL_HOSTS, True),
            "@local": ("local", False), "web  @local": ("local", True),
            "@typo": ("typo", False), "web @typo": ("typo", True)}


def _d12_names(targets):
    if not isinstance(targets, list):
        return targets
    return [getattr(h, "name", h) for h in targets]


def d12_want(old, raw):
    """(arg, target names, defaulted_to_local, error) by hand."""
    tok, named = D12_ARGS[raw]
    write = old == "write" or (old == "flag" and named)
    arg = "web" if named else ""
    if tok == "typo":
        return (arg, None, False, render(*UNKNOWN[:1], **UNKNOWN[1]))
    if tok is None:
        names = ["local"] if write else ["local", "nas", "pve1"]
    elif tok == ALL_HOSTS:
        names = ["local", "nas", "pve1"]
    else:
        names = [tok.lower()]
    return (arg, names, write and tok is None, None)


bot = bot_on(REGISTRIES["multi"])
_hint = "\n\n" + render("host_local_only_hint")
for name, old in OLD_TG.items():
    for raw in D12_ARGS:
        want = d12_want(old, raw)
        # The hand table is the old code's answer: its own resolver and
        # its own hint, as each command called them.
        # `_flag_targets` as it was: a listing is a read without the
        # hint, anything named a write with it. Spelled out here because
        # D12 removes it; where it still exists it has to agree.
        listing = not hosts.split_host_target(raw)[0].strip()
        write = old == "write" or (old == "flag" and not listing)
        o = call(bot._resolve_targets, raw, write=write)
        o = o if isinstance(o, tuple) and len(o) == 3 else ("raised",) * 3
        old_got = (o[0], _d12_names(o[1]),
                   write and bot._host_hint(raw) == _hint, o[2])
        checks[f"D12 TG /{name} {raw!r}: the old resolver gives "
               f"{want[1] or 'the unknown host'}"] = old_got == want
        if old == "flag" and hasattr(bot, "_flag_targets"):
            f = call(bot._flag_targets, f"/{name} {raw}")
            checks[f"D12 TG /{name} {raw!r}: _flag_targets agrees"] = (
                isinstance(f, tuple) and len(f) == 4
                and (f[0], _d12_names(f[1]), f[3] == _hint, f[2]) == want)
        aim = call(getattr(bot, "_aim", None), _declared.get(name), raw)
        got = ((aim[0], _d12_names(aim[1]), aim[2], aim[3])
               if isinstance(aim, tuple) and len(aim) == 4 else aim)
        checks[f"D12 TG /{name} {raw!r}: the declared "
               f"{_declared.get(name)!r} aims the same"] = got == want
        word = call(getattr(bot, "_word_aim", None), name,
                    f"/{name} {raw}".rstrip())
        checks[f"D12 TG /{name} {raw!r}: the dispatcher's aim is the "
               f"declared one"] = (word == aim and isinstance(aim, tuple)
                                   and len(aim) == 4)

# An alias aims by its command's declaration; a word that picks no host
# gets no aim at all, and its argument is nobody's business here.
checks["D12 TG /dryrun aims as check is declared"] = (
    call(getattr(bot, "_word_aim", None), "dryrun", "/dryrun @nas")
    == call(getattr(bot, "_aim", None), "read", "@nas")
    and len(call(getattr(bot, "_aim", None), "read", "@nas")) == 4)
for name in sorted(n for n, m in _declared.items() if m == "none"):
    checks[f"D12 TG /{name} picks no host: no aim"] = (
        call(getattr(bot, "_word_aim", None), name, f"/{name} @nas") is None
        and getattr(bot, "_word_aim", None) is not None)

# One host: the dispatcher parses nothing and hands the argument on as
# typed (stripped at the ends, as every command did), no targets, no
# hint, no error.
parsed.clear()
hosts.split_host_target = _counting_split
try:
    for setup in ("none", "one"):
        bot = bot_on(REGISTRIES[setup])
        for name in OLD_TG:
            for raw in RAW:
                got = call(getattr(bot, "_word_aim", None), name,
                           f"/{name} {raw}")
                checks[f"D12 TG {setup} /{name} {raw!r}: the argument "
                       f"untouched, no targets"] = (
                    isinstance(got, tuple) and len(got) == 4
                    and got[0] == raw.strip() and got[1] is None
                    and got[2] is False and got[3] is None)
finally:
    hosts.split_host_target = _real_split
checks["D12 TG single host: the dispatcher never parses the @-token"] = (
    parsed == [] and hasattr(telegram_bot.TelegramBot, "_word_aim"))

# Declaration and methods agree: every method a host-picking word routes
# to takes the aim, and none a no-host word routes to needs one. A wrong
# declaration would otherwise only show as a TypeError at dispatch.
import inspect                                     # noqa: E402

_routes = getattr(telegram_bot.TelegramBot, "_TEXT_ROUTES", None) or {}
for _word, _entry in sorted(_routes.items()):
    _spec = commands.for_word(_word) if hasattr(commands, "for_word") else None
    _picks = _spec is not None and _spec.targeting != "none"
    _all = ([_entry["bare"], _entry["arg"]] + list(_entry["exact"].values())
            if isinstance(_entry, dict) else [])
    for _method in sorted({r[0] for r in _all}):
        _fn = getattr(telegram_bot.TelegramBot, _method, None)
        _p = (inspect.signature(_fn).parameters.get("aim")
              if _fn is not None else None)
        if _picks:
            _ok = _p is not None
        else:
            _ok = _fn is not None and (_p is None
                                       or _p.default is not _p.empty)
        checks[f"D12 TG /{_word} → {_method}: "
               f"{'takes the aim' if _picks else 'needs no aim'}"] = _ok
checks["D12 TG the route table was read"] = len(_routes) > 30

# The walk asks for the aim once per step and hands it on.
_walk = srcslice.method_source(telegram_bot.TelegramBot, "_handle_message")
checks["D12 TG the walk aims by the word before calling the command"] = (
    srcslice.in_order(_walk, "self._word_aim(word, text)",
                      "getattr(self, method)("))

# ── Discord: the same core, the `host` option as typed ────────────────
# Discord has no `@` to parse: the option holds a bare name, and `all`
# (any case) is the sentinel. `_targets` answers None for "no such
# host", where the core answers ([], Reply).
import discord_bot                                 # noqa: E402


def dc_on(registry, checker=None):
    bot = discord_bot.DiscordBot.__new__(discord_bot.DiscordBot)
    bot.hosts = registry
    bot.checker = checker
    return bot


def names_of(targets):
    if not isinstance(targets, list):
        return targets
    return [getattr(h, "name", h) for h in targets]


#: The option value → the token the core gets.
DC_TOKEN = {None: None, "": None, "nas": "nas", "NAS": "NAS",
            " nas ": " nas ", "all": ALL_HOSTS, "ALL": ALL_HOSTS,
            " All ": ALL_HOSTS, "typo": "typo"}
EVERY = ["local", "nas", "pve1"]
#: Multi-host, by hand: what a read and a write reach (None = unknown).
DC_MULTI = {
    None: (EVERY, ["local"]), "": (EVERY, ["local"]),
    "nas": (["nas"], ["nas"]), "NAS": (["nas"], ["nas"]),
    " nas ": (["nas"], ["nas"]),
    "all": (EVERY, EVERY), "ALL": (EVERY, EVERY), " All ": (EVERY, EVERY),
    "typo": (None, None),
}
# Since D13 one method answers both, by mode (`_targets`); the tables
# are what `_hosts_for` (read) and `_write_hosts_for` (write) gave.
dc = dc_on(REGISTRIES["multi"])
_dc_targets = getattr(dc, "_targets", None)
for opt, (want_read, want_write) in DC_MULTI.items():
    for mode, want in (("read", want_read), ("write", want_write)):
        cell = f"multi/{mode}/host:{opt!r}"
        got = call(_dc_targets, mode, opt)
        checks[f"DC {cell} → {want}"] = names_of(got) == want
        core = call(by_mode[mode], REGISTRIES["multi"], DC_TOKEN[opt])
        same = (isinstance(core, tuple) and len(core) == 2
                and got == (None if core[1] is not None else core[0]))
        checks[f"DC {cell}: same targets as the core"] = same

# One host: a read keeps its own path — the registry's one host, not the
# core's `[None]` — and `all` stays an unknown host there, as today.
# Writes ignore the option on one host (the core's `[None]`).
DC_ONE_READ = {None: ["local"], "": ["local"], "local": ["local"],
               "LOCAL": ["local"], "nas": None, "all": None, "ALL": None,
               "zzz": None}
dc = dc_on(REGISTRIES["one"])
for opt, want in DC_ONE_READ.items():
    checks[f"DC one/read/host:{opt!r} → {want}"] = (
        names_of(call(getattr(dc, "_targets", None), "read", opt)) == want)
    checks[f"DC one/write/host:{opt!r} → [None]"] = (
        call(getattr(dc, "_targets", None), "write", opt) == [None])
dc = dc_on(None)
for opt in DC_ONE_READ:
    checks[f"DC none/read/host:{opt!r} → [None]"] = (
        call(getattr(dc, "_targets", None), "read", opt) == [None])

_dc_body = srcslice.method_source(discord_bot.DiscordBot, "_targets")
checks["DC _targets routes multi-host hosts through "
       "container_flags.targets_for"] = (
    _dc_body is not None and "container_flags.targets_for(" in _dc_body)

# ── D13: Discord's dispatcher picks the hosts, by the declaration ─────
# What each command's handler called before D13, read off discord_bot.py
# at 68ea95d by hand: "read" `_hosts_for`, "write" `_write_hosts_for`,
# "list" the one while no container is named and the other once one is.
# /updates resolved nothing (it lists the pending file); /groups and
# /audit called `_hosts_for` with no option to fill it, /groups with None
# outright. Written out rather than derived, so a changed declaration
# has to change this table too.
OLD_DC = {
    "status": "read", "check": "read", "logs": "read",
    "checkimages": "read", "cleanup": "read",
    "pin": "list", "autoupdate": "list", "protect": "list",
    "cooldown": "list", "trustrunning": "list", "askmajor": "list",
    "unpin": "write", "note": "write", "setlink": "write",
    "update": "write", "updateall": "write",
    "start": "write", "stop": "write", "restart": "write",
    "groups": "read", "audit": "read", "updates": "read",
}
_D13_TARGETING = {c.name for c in commands.COMMANDS
                  if c.targeting != "none"}
checks["D13 DC the old-handler table covers every command that "
       "reaches hosts"] = set(OLD_DC) == _D13_TARGETING
if set(OLD_DC) != _D13_TARGETING:
    print(f"  → OLD_DC {sorted(set(OLD_DC) ^ _D13_TARGETING)}")
#: The declarations without a `host` option on Discord: the dispatcher
#: does not read one for them, so they reach every host whatever comes
#: in (Discord would not send it; a forged payload changes nothing).
#: /audit was one of them until D14 gave it the option.
DC_NO_OPTION = {"updates", "groups"}
#: Every option spelling the two tables above hold, per registry.
DC_OPT_FORMS = {"multi": tuple(DC_MULTI), "one": tuple(DC_ONE_READ),
                "none": tuple(DC_ONE_READ)}


def _dc_old(registry_key, kind, opt):
    """What the old resolver gave, from the tables above (names)."""
    if registry_key == "none":
        return [None]
    if registry_key == "one":
        return DC_ONE_READ[opt] if kind == "read" else [None]
    return DC_MULTI[opt][0 if kind == "read" else 1]


for reg_key in ("multi", "one", "none"):
    dc = dc_on(REGISTRIES[reg_key])
    dc._unknown_host = lambda name: render("host_unknown", name=name)
    aim_for = getattr(dc, "_aim_for", None)
    for name, kind in sorted(OLD_DC.items()):
        for opt in DC_OPT_FORMS[reg_key]:
            for container in (None, "web"):
                opts = {"host": opt, "container": container}
                sent = None if name in DC_NO_OPTION else opt
                k = kind
                if kind == "list":
                    k = "read" if not container else "write"
                want = _dc_old(reg_key, k, sent)
                got = call(aim_for, name, opts)
                ok = (isinstance(got, tuple) and len(got) == 2
                      and names_of(got[0]) == names_of(want)
                      and got[1] == (render("host_unknown", name=sent)
                                     if want is None else None))
                checks[f"D13 DC {reg_key} /{name} host:{opt!r} "
                       f"container:{container!r} → {names_of(want)}"] = ok
    for c in commands.COMMANDS:
        if c.targeting == "none":
            checks[f"D13 DC {reg_key} /{c.name} gets no aim"] = (
                call(aim_for, c.name, {"host": "nas"}) is None)
    checks[f"D13 DC {reg_key} an unknown command gets no aim"] = (
        call(aim_for, "nosuch", {"host": "nas"}) is None)
    # A confirmation button re-resolves from the params it saved, which
    # carry no `container` for /updateall: still a write, still local.
    got = call(aim_for, "updateall", {"host": None, "approved": []})
    checks[f"D13 DC {reg_key} a press with no container stays a write"] = (
        isinstance(got, tuple) and names_of(got[0]) == names_of(
            _dc_old(reg_key, "write", None)))

# Autocomplete with `host: all` lists the LOCAL host's containers — it
# does not walk every host while someone is typing, and it does not take
# whichever host happens to come first. `build_hosts` always puts local
# first, so the second registry below is hand-built with local second:
# it pins that the local host is asked for, not the order relied on.


class _Backend:
    def __init__(self, names):
        self.names, self.calls = names, 0

    def run(self, args, **_kw):
        self.calls += 1
        return types.SimpleNamespace(stdout="\n".join(self.names) + "\n",
                                     returncode=0)


def _autocomplete(order, opt):
    local_be, nas_be = _Backend(["web", "db"]), _Backend(["plex"])
    hs = {"local": ManagedHost("local", local_be, None, None, is_local=True),
          "nas": ManagedHost("nas", nas_be, None, None)}
    bot = dc_on(HostRegistry([hs[n] for n in order]),
                checker=types.SimpleNamespace(backend=local_be))
    got = call(bot._container_names, opt)
    return got, (local_be.calls, nas_be.calls)


for order in (("local", "nas"), ("nas", "local")):
    for opt in ("all", "ALL", " all "):
        got, calls = _autocomplete(order, opt)
        checks[f"DC autocomplete host:{opt!r} (registry {'/'.join(order)}) "
               f"lists local only"] = got == ["web", "db"] and calls == (1, 0)
    got, calls = _autocomplete(order, "nas")
    checks[f"DC autocomplete host:'nas' (registry {'/'.join(order)}) "
           f"lists nas"] = got == ["plex"] and calls == (0, 1)

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
