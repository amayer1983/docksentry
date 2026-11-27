#!/usr/bin/env python3
"""Listing a flag across hosts shows what is set, not a wall of "none".

`/pin dsentry-web @srv30` then `/pin` reported "no pinned containers" and
the local-host-only hint — because the LIST mode of a flag command
inherited the WRITE default (local), while a listing is a read and should
span every host like `/status`. Found live on the multi-host bench: the
pin was on srv30, the store proved it, and `/pin` said there were none.

Two halves. The targeting — list mode resolves to every host — is a
front-end concern (the declaration Telegram's dispatcher reads since
D12, Discord's since D13).
This pins down the CORE half: `apply_flag`/`set_cooldown` in list mode
across several hosts must show only the hosts that have entries, and say
"none" exactly once, only when nothing is set anywhere. A pin on one host
must not come buried under four other hosts' "none"s. And a single-host
install must still get its one host-less line, byte-for-byte.
"""
import os
import sys

APP = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, APP)
import container_flags as cf  # noqa: E402

checks = {}


class Store:
    def __init__(self, pinned=()):
        self._p = list(pinned)

    def get_pinned(self):
        return list(self._p)


class Host:
    def __init__(self, name, local=False):
        self.name = name
        self.is_local = local


PIN = cf.FLAGS["pin"]
_be = lambda h: None  # noqa: E731  — list mode never touches the backend


def listing(targets, stores):
    return cf.apply_flag(PIN, targets, store_for=lambda h: stores[h],
                         backend_for=_be, partial=None)


# ── multi-host: entries on ONE host only ─────────────────────────────
a, b, c = Host("local", local=True), Host("srv30"), Host("srv40")
stores = {a: Store(), b: Store(["dsentry-web"]), c: Store()}
out = listing([a, b, c], stores)
keys = [r.key for r in out.replies]
checks["only the host with entries is listed"] = keys == ["pin_list"]
checks["…and it is the right host"] = out.replies[0].host is b
checks["…with the entry in it"] = "dsentry-web" in out.replies[0].items
checks["empty hosts produce no line at all"] = (
    "pin_empty" not in keys and len(out.replies) == 1)

# ── multi-host: nothing set anywhere → exactly one "none" ────────────
stores = {a: Store(), b: Store(), c: Store()}
out = listing([a, b, c], stores)
checks["nothing anywhere says 'none' exactly once"] = (
    [r.key for r in out.replies] == ["pin_empty"])
checks["…host-less (not attributed to one of several)"] = (
    out.replies[0].host is None)

# ── entries on TWO hosts → both listed, no empties ───────────────────
stores = {a: Store(["x"]), b: Store(["y"]), c: Store()}
out = listing([a, b, c], stores)
checks["several hosts with entries are all listed"] = (
    [r.key for r in out.replies] == ["pin_list", "pin_list"]
    and {r.host for r in out.replies} == {a, b})

# ── single host still gets its one host-less line ────────────────────
# `[None]` is the pseudo-host the single-host callers pass.
out = listing([None], {None: Store()})
checks["single host, empty: one host-less 'none' line"] = (
    [r.key for r in out.replies] == ["pin_empty"]
    and out.replies[0].host is None)
out = listing([None], {None: Store(["web"])})
checks["single host, set: one host-less list line"] = (
    [r.key for r in out.replies] == ["pin_list"]
    and out.replies[0].host is None
    and "web" in out.replies[0].items)

# ── set_cooldown list mode follows the same rule ─────────────────────
class CdStore:
    def __init__(self, cds=None):
        self._c = dict(cds or {})

    def get_cooldowns(self):
        return dict(self._c)


cd = {a: CdStore(), b: CdStore({"dsentry-web": 60}), c: CdStore()}
out = cf.set_cooldown([a, b, c], store_for=lambda h: cd[h],
                      backend_for=_be, partial=None, seconds=None)
checks["cooldown list: only the host with one is shown"] = (
    [r.key for r in out.replies] == ["cooldown_list"]
    and out.replies[0].host is b)
cd = {a: CdStore(), b: CdStore(), c: CdStore()}
out = cf.set_cooldown([a, b, c], store_for=lambda h: cd[h],
                      backend_for=_be, partial=None, seconds=None)
checks["cooldown list: one 'none' when none anywhere"] = (
    [r.key for r in out.replies] == ["cooldown_empty"]
    and out.replies[0].host is None)

# ── the front ends resolve a listing to every host ───────────────────
# Telegram since D12: the six flag commands are declared
# "list_read_else_write" in commands.py, the dispatcher aims them by that
# (`TelegramBot._word_aim`), and the core turns it into every host while
# nothing is named and the local one once a container is. T2 drives it
# through `_handle_message`; the rows that show it are checked here to be
# in its table, for every one of the six.
import commands  # noqa: E402

FLAG_CMDS = ("pin", "autoupdate", "cooldown", "protect", "trustrunning",
             "askmajor")
checks["Telegram: the six flag commands are declared read-to-list, "
       "write-to-set"] = (
    sorted(c.name for c in commands.COMMANDS
           if c.targeting == "list_read_else_write") == sorted(FLAG_CMDS))


class _Reg:
    is_multi = True

    def __init__(self, hosts):
        self._h = hosts
        self.local = hosts[0]

    def __iter__(self):
        return iter(self._h)


_reg = _Reg([a, b, c])
try:
    _list = cf.targets_for("list_read_else_write", _reg, None, listing=True)
    _set = cf.targets_for("list_read_else_write", _reg, None, listing=False)
except Exception as e:  # noqa: BLE001
    _list = _set = ("raised", repr(e))
checks["…which lists across every host and sets on the local one"] = (
    _list == ([a, b, c], None) and _set == ([a], None))
import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "t2", os.path.join(os.path.dirname(__file__),
                       "test_telegram_dispatch_matrix.py"))
_t2 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_t2)
for _cmd in FLAG_CMDS:
    _rows = [("multi", f"/{_cmd}"), ("multi", f"/{_cmd} @nas"),
             ("multi", f"/{_cmd} web"), ("single", f"/{_cmd} @nas")]
    checks[f"…and T2 drives /{_cmd} listing and setting, multi and single"] = (
        all(r in _t2.EXPECTED for r in _rows))
# Discord since D13: its dispatcher aims by the same declaration
# (`DiscordBot._aim_for`), every host while nothing is named and the
# local one once a container is. T4 drives the six through `_dispatch`;
# the rows are checked to be in its table, and the aim on a real
# registry here.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
_spec4 = importlib.util.spec_from_file_location(
    "t4", os.path.join(os.path.dirname(__file__),
                       "test_discord_dispatch_matrix.py"))
_t4 = importlib.util.module_from_spec(_spec4)
_spec4.loader.exec_module(_t4)
import discord_bot  # noqa: E402
from hosts import HostRegistry, ManagedHost  # noqa: E402

_dreg = HostRegistry([ManagedHost("local", None, None, None, is_local=True),
                      ManagedHost("nas", None, None, None)])
_dbot = discord_bot.DiscordBot.__new__(discord_bot.DiscordBot)
_dbot.hosts = _dreg


def _aimed(cmd, opts):
    fn = getattr(_dbot, "_aim_for", None)
    try:
        aim = fn(cmd, opts) if fn else None
    except Exception as e:  # noqa: BLE001
        return ("raised", repr(e))
    return None if aim is None else [h.name for h in aim.targets or ()]


for _cmd in FLAG_CMDS:
    _rows = [("multi", f"/{_cmd}"), ("multi", f"/{_cmd} host:nas"),
             ("multi", f"/{_cmd} container:web"), ("one", f"/{_cmd}")]
    checks[f"Discord: T4 drives /{_cmd} listing and setting, multi and one"] = (
        all(r in _t4.EXPECTED for r in _rows))
    checks[f"Discord: /{_cmd} lists across every host, sets on the local one"] = (
        _aimed(_cmd, {}) == ["local", "nas"]
        and _aimed(_cmd, {"container": "web"}) == ["local"])

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
