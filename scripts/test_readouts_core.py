#!/usr/bin/env python3
"""/groups, /events, /settings and /hosts: one core, three renderers.

What the four read-only answers contain — which groups and members, which
events and in what order, which settings, which hosts and where they are
— is decided in `app/readouts.py`. Telegram, Discord and the Web UI's
event card only turn that into their own text. This procedure holds two
things to that:

  * GOLDEN: every answer as the channels gave it before the split, byte
    for byte, through each channel's real entry point (Telegram's
    `_handle_message`, Discord's `_on_event`, the Web UI's `do_GET`), in
    states the dispatch matrices never reach: groups on two hosts with
    odd members, a full event log, set settings, and the event file
    broken in every shape the readers have to survive. The table was
    generated from the tree before the split (`--snapshot`), so a green
    run on the split tree is the proof that the move changed nothing a
    user reads.
  * the core itself: its data for the same states, and that no channel
    keeps a private copy of a reader or a decision.

The worlds are the dispatch matrices' fixtures (imported), so the same
traps hold: anything reaching a real process or socket turns its row red.

`python3 scripts/test_readouts_core.py --snapshot [--app DIR]` prints the
golden table from DIR's app code (default this tree's).
"""
import contextlib
import io
import json
import os
import pprint
import shutil
import sys

import test_telegram_dispatch_matrix as m        # noqa: E402  (sets sys.path)
import test_discord_dispatch_matrix as dm        # noqa: E402
import test_web_action_matrix as wm              # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))

# ── the states ─────────────────────────────────────────────────────────
#: Twenty events: every monitor kind the chats render, one kind no key
#: exists for, one whose detail misses its placeholder, one with a
#: detail that is not a mapping, and resources for the Web card's
#: second line. More than the chats' limit of 15, so the cut shows.
_EVENTS = [
    {"timestamp": f"2026-11-0{i % 9 + 1} 0{i % 10}:00:00",
     "container": c, "kind": k, "detail": d}
    for i, (c, k, d) in enumerate([
        ("web", "exited", {"code": 1}),
        ("db", "unhealthy", {"prev": "healthy"}),
        ("web", "oom", {"code": 137}),
        ("cache", "recovered", {}),
        ("web", "crash_restart", {"code": 2, "count": 3, "window": 5}),
        ("db", "crash_restart_nocode", {"count": 4, "window": 10}),
        ("web", "weird_kind", {"x": 1}),
        ("web", "exited", {}),
        ("db", "exited", ["not", "a", "mapping"]),
        ("web", "unhealthy", None),
        ("media", "exited", {"code": 3}),
        ("media", "oom", {"code": 9}),
        ("web", "recovered", {}),
        ("db", "exited", {"code": 4}),
        ("web", "exited", {"code": 5}),
        ("db", "unhealthy", {"prev": "starting"}),
        ("web", "exited", {"code": 6}),
        ("db", "exited", {"code": 7}),
        ("web", "oom", {"code": 8}),
        ("cache", "exited", {"code": 9}),
    ])]
_EVENTS[2]["resources"] = {"host": "92%", "mem": "web 1.2 GB, db 300 MB",
                           "cpu": "web 80%", "oom_flag": "yes"}
_EVENTS[11]["resources"] = {"at": "after", "victim": "512 MB",
                            "cpu_quiet": "3", "load": "1.5"}
del _EVENTS[3]["timestamp"]
del _EVENTS[4]["container"]
del _EVENTS[5]["kind"]

#: The event file in each shape a reader meets: the bytes as written.
EVENT_FILES = {
    "full": json.dumps(_EVENTS).encode(),
    "ev_three": json.dumps(_EVENTS[:3]).encode(),
    "ev_corrupt": b"{not json",
    "ev_dict": b'{"a": 1}',
    "ev_null": b"null",
    "ev_empty_list": b"[]",
    "ev_string": b'"abc"',
    "ev_number": b"5",
    "ev_zero": b"0",
    "ev_nondict": json.dumps([_EVENTS[0], 7, "x"]).encode(),
    "ev_only_nondict": b"[7, null]",
    "ev_badbyte": b'[{"container": "caf\xe9"}]',
}

#: The groups file in shapes the store lets through: no name, an empty
#: name, members missing, members null, members empty — written raw,
#: because `save_group` would tidy every one of them away.
_ODD_GROUPS = {
    "noname": {"containers": ["web", "db"], "restart_dependents": True},
    "blank": {"name": "", "containers": ["webdav"]},
    "nomembers": {"name": "No members"},
    "nullmembers": {"name": "Null", "containers": None},
    "emptymembers": {"name": "Empty", "containers": []},
}

STATES = ("empty", "full", "groups_odd") + tuple(
    s for s in EVENT_FILES if s != "full")


def _store_of(tg, host):
    return tg._store_for(host if tg.hosts else None)


def seed(cfg, tg, state):
    """Lay `state` into a freshly built world. `tg` is its Telegram bot,
    which knows the host stores the way every channel asks them."""
    import maintenance
    multi = bool(tg.hosts) and getattr(tg.hosts, "is_multi", False)
    if state in EVENT_FILES:
        with open(cfg.monitor_events_file, "wb") as f:
            f.write(EVENT_FILES[state])
    if state == "full":
        local = _store_of(tg, "local")
        local.save_group("media", "Media VPN", ["web", "sonarr", "db"],
                         restart_dependents=True)
        local.save_group("solo", "Solo", ["webdav"])
        local.save_group("pair", "Pair", ["gluetun", "pihole"])
        if multi:
            nas = _store_of(tg, "nas")
            nas.save_group("nasgrp", "NAS Group", ["web", "media"],
                           restart_dependents=True)
            nas.pin("web")
            nas.save_autoupdate(["media"])
        local.pin("db")
        local.pin("web")
        local.save_autoupdate(["webdav", "db"])
        cfg.debug = True
        cfg.auto_selfupdate = True
        cfg.exclude_containers = ["x1", "x2"]
        cfg.cron_schedule = "15 4 * * 1"
        maintenance.enable(cfg)
    if state == "groups_odd":
        with open(cfg.groups_file, "w", encoding="utf-8") as f:
            json.dump(_ODD_GROUPS, f)


# ── the commands ───────────────────────────────────────────────────────
TG_SETUPS = ("multi", "single", "none")
TG_GROUPS = ("/groups", "/groups @nas", "/groups @all", "/groups media",
             "/groups vpn", "/groups MEDIA VPN", "/groups nasgrp",
             "/groups nasgrp @nas", "/groups nasgrp @all", "/groups solo",
             "/groups pair", "/groups nope", "/groups a", "/groups noname",
             "/groups No members", "/groups blank", "/groups Null",
             "/groups empty")
TG_REST = ("/settings", "/hosts", "/hosts check nas", "/hosts check NAS",
           "/hosts check local", "/hosts check ssh://y", "/hosts check")
TG_EVENTS = ("/events",)

DC_SETUPS = ("multi", "one")
DC_GROUPS = ((), (("host", "nas"),), (("host", "all"),))
DC_REST = (("settings", ()), ("hosts", ()), ("hosts", (("check", "nas"),)),
           ("hosts", (("check", "ssh://y"),)))

WEB_SETUPS = ("multi", "one")


def _tg_cmds(state):
    if state == "empty" or state == "full":
        return TG_GROUPS + TG_EVENTS + TG_REST
    if state == "groups_odd":
        return TG_GROUPS
    return TG_EVENTS


def _dc_cmds(state):
    groups = [("groups", o) for o in DC_GROUPS]
    if state in ("empty", "full"):
        return groups + [("events", ())] + list(DC_REST)
    if state == "groups_odd":
        return groups
    return [("events", ())]


def _web(state):
    return state in EVENT_FILES or state == "empty"


# ── the drivers ────────────────────────────────────────────────────────
def _tg_row(setup, state, text):
    import hosts as hostslib
    hostslib.forget_unreachable()
    m.EVENTS.clear()
    del m.ESCAPES[:]
    del m.STARTED[:]
    del m.THREAD_ERRORS[:]
    real_clock = hostslib.time
    hostslib.time = m._FrozenClock
    try:
        bot, checker, backends, log, data = m.build(setup)
        seed(bot.config, bot, state)
        for b in backends.values():
            del b.calls[:]
        m.EVENTS.clear()
        rec = m._drive(bot, checker, backends, log, data, text, short=str)
    finally:
        hostslib.time = real_clock
    shutil.rmtree(data, ignore_errors=True)
    rec["escapes"] = list(m.ESCAPES)
    return rec


class _SeededDiscordRow(dm.Row):
    STATE = [None]

    def __init__(self, setup):
        super().__init__(setup)
        seed(self.cfg, self.tg, self.STATE[0])


def _dc_row(setup, state, name, opts):
    real = dm.Row
    _SeededDiscordRow.STATE[0] = state
    dm.Row = _SeededDiscordRow
    try:
        rec, escapes = dm.run_scenario(setup, [("cmd", name, list(opts))])
    finally:
        dm.Row = real
    step = rec["steps"][0]
    return {"out": step.get("out", []), "hosts": step.get("hosts", {}),
            "events": step.get("events", []), "raised": step.get("raised"),
            "escapes": escapes}


class _SeededWebRow(wm.Row):
    STATE = [None]
    RAW = [b""]

    def request(self, *a, **kw):
        raw = super().request(*a, **kw)
        self.RAW[0] = raw
        return raw

    def __init__(self, setup):
        super().__init__(setup)
        self.cfg.web_setup_done = True      # the page, not the wizard
        seed(self.cfg, self.bot, self.STATE[0])


def _event_card(body):
    """The Web UI's event card out of the History page, as the reader
    sees it: from its heading to the end of its card."""
    from i18n import get_translator
    head = f"<h2>{get_translator('en')('web_events')}</h2>"
    i = body.find(head)
    if i < 0:
        return "<no event card>"
    j = body.find('<div class="card">', i)
    k = body.find("</main>", i)
    ends = [x for x in (j, k) if x >= 0]
    return body[i:min(ends)] if ends else body[i:]


def _web_row(setup, state):
    real = wm.Row
    _SeededWebRow.STATE[0] = state
    _SeededWebRow.RAW[0] = b""
    wm.Row = _SeededWebRow
    try:
        rec, escapes = wm.run_scenario(setup, [wm.G("/history")])
    finally:
        wm.Row = real
    step = rec["steps"][0]
    head, _, body = _SeededWebRow.RAW[0].partition(b"\r\n\r\n")
    status = head.split(b" ", 2)[1].decode() if head else ""
    return {"status": status,
            "card": _event_card(body.decode("utf-8", "replace")),
            "out": step.get("out", []), "raised": step.get("raised"),
            "escapes": escapes}


def all_rows():
    """((channel, setup, state, label), record) for every row."""
    rows = []
    for state in STATES:
        for setup in TG_SETUPS:
            for text in _tg_cmds(state):
                rows.append((("telegram", setup, state, text),
                             lambda s=setup, st=state, t=text:
                             _tg_row(s, st, t)))
        for setup in DC_SETUPS:
            for name, opts in _dc_cmds(state):
                label = "/" + name + "".join(f" {k}:{v}" for k, v in opts)
                rows.append((("discord", setup, state, label),
                             lambda s=setup, st=state, n=name, o=opts:
                             _dc_row(s, st, n, o)))
        if _web(state):
            for setup in WEB_SETUPS:
                rows.append((("web", setup, state, "GET /history"),
                             lambda s=setup, st=state: _web_row(s, st)))
    return rows


def _no_version(v):
    """The pages carry the running version (footer link, ?v= on app.js).
    A version bump is not a change of what a readout says, so the table
    holds <VERSION> where the version stands."""
    from version import VERSION
    if isinstance(v, str):
        return v.replace(VERSION, "<VERSION>")
    if isinstance(v, dict):
        return {k: _no_version(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return type(v)(_no_version(x) for x in v)
    return v


def _run_all():
    out = {}
    sink = io.StringIO()
    for key, fn in all_rows():
        with contextlib.redirect_stderr(sink):
            out[key] = _no_version(fn())
    return out


def snapshot():
    got = _run_all()
    print("GOLDEN = {")
    for key, rec in got.items():
        print(f"    {key!r}:")
        print(textwrap_indent(pprint.pformat(rec, width=72, sort_dicts=True),
                              "        ") + ",")
    print("}")


def textwrap_indent(s, pre):
    return "\n".join(pre + line for line in s.splitlines())


# ── expected, generated by --snapshot from the tree before the split (610c46b) ──
GOLDEN = {
    ('telegram', 'multi', 'empty', '/groups'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['No container groups configured yet. Create one in the Web UI '
                 '→ Groups.',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @nas',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @dead',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @refused',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @flaky'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/groups @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @nas'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/groups @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['No container groups configured yet. Create one in the Web UI '
                 '→ Groups.',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @nas',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @dead',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @refused',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @flaky'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/groups media'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `media`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/groups vpn'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `vpn`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/groups MEDIA VPN'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `MEDIA VPN`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/groups nasgrp'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/groups nasgrp @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/groups nasgrp @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/groups solo'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `solo`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/groups pair'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `pair`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/groups nope'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nope`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/groups a'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `a`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/groups noname'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `noname`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/groups No members'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `No members`. Try /groups to list '
                 'them.'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/groups blank'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `blank`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/groups Null'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `Null`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/groups empty'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `empty`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 No container events recorded yet. Health flips, non-zero '
                 'exits, OOM kills and crash-restarts will show up here.'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/settings'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚙️ *Current Settings*\n'
                 '\n'
                 '🗓️ Schedule: `0 18 * * *`\n'
                 '🌍 Language: `en`\n'
                 '🔄 Auto-Selfupdate: OFF\n'
                 '🔍 Debug: OFF\n'
                 '🚫 Exclude: `-`\n'
                 '📌 Pinned: `-`\n'
                 '⚡ Auto-Update: `-`'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/hosts'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🖥 *Managed hosts*\n'
                 '• `local` — `local`\n'
                 '• `nas` — `ssh://nas`\n'
                 '• `dead` — `ssh://dead`\n'
                 '• `refused` — `ssh://refused`\n'
                 '• `flaky` — `ssh://flaky`'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/hosts check nas'):
        {'escapes': [],
         'events': ["RemoteBackend('ssh://nas')",
                    "hostcheck.preflight('ssh://nas')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `ssh://nas`\n'
                 '• Nothing answered at `ssh://nas` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/hosts check NAS'):
        {'escapes': [],
         'events': ["RemoteBackend('ssh://nas')",
                    "hostcheck.preflight('ssh://nas')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `ssh://nas`\n'
                 '• Nothing answered at `ssh://nas` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/hosts check local'):
        {'escapes': [],
         'events': ["RemoteBackend('local')", "hostcheck.preflight('local')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `local`\n'
                 '• Nothing answered at `local` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/hosts check ssh://y'):
        {'escapes': [],
         'events': ["RemoteBackend('ssh://y')",
                    "hostcheck.preflight('ssh://y')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `ssh://y`\n'
                 '• Nothing answered at `ssh://y` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'multi', 'empty', '/hosts check'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['Usage: `/hosts check <endpoint>` — for example `/hosts check '
                 'ssh://user@10.0.0.5`'],
         'raised': None},
    ('telegram', 'single', 'empty', '/groups'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['No container groups configured yet. Create one in the Web UI '
                 '→ Groups.'],
         'raised': None},
    ('telegram', 'single', 'empty', '/groups @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `@nas`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'empty', '/groups @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `@all`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'empty', '/groups media'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `media`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'empty', '/groups vpn'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `vpn`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'empty', '/groups MEDIA VPN'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `MEDIA VPN`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'empty', '/groups nasgrp'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'empty', '/groups nasgrp @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp @nas`. Try /groups to list '
                 'them.'],
         'raised': None},
    ('telegram', 'single', 'empty', '/groups nasgrp @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp @all`. Try /groups to list '
                 'them.'],
         'raised': None},
    ('telegram', 'single', 'empty', '/groups solo'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `solo`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'empty', '/groups pair'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `pair`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'empty', '/groups nope'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nope`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'empty', '/groups a'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `a`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'empty', '/groups noname'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `noname`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'empty', '/groups No members'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `No members`. Try /groups to list '
                 'them.'],
         'raised': None},
    ('telegram', 'single', 'empty', '/groups blank'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `blank`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'empty', '/groups Null'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `Null`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'empty', '/groups empty'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `empty`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'empty', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 No container events recorded yet. Health flips, non-zero '
                 'exits, OOM kills and crash-restarts will show up here.'],
         'raised': None},
    ('telegram', 'single', 'empty', '/settings'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚙️ *Current Settings*\n'
                 '\n'
                 '🗓️ Schedule: `0 18 * * *`\n'
                 '🌍 Language: `en`\n'
                 '🔄 Auto-Selfupdate: OFF\n'
                 '🔍 Debug: OFF\n'
                 '🚫 Exclude: `-`\n'
                 '📌 Pinned: `-`\n'
                 '⚡ Auto-Update: `-`'],
         'raised': None},
    ('telegram', 'single', 'empty', '/hosts'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['This instance manages a single host.'],
         'raised': None},
    ('telegram', 'single', 'empty', '/hosts check nas'):
        {'escapes': [],
         'events': ["RemoteBackend('nas')", "hostcheck.preflight('nas')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `nas`\n'
                 '• Nothing answered at `nas` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'single', 'empty', '/hosts check NAS'):
        {'escapes': [],
         'events': ["RemoteBackend('NAS')", "hostcheck.preflight('NAS')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `NAS`\n'
                 '• Nothing answered at `NAS` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'single', 'empty', '/hosts check local'):
        {'escapes': [],
         'events': ["RemoteBackend('local')", "hostcheck.preflight('local')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `local`\n'
                 '• Nothing answered at `local` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'single', 'empty', '/hosts check ssh://y'):
        {'escapes': [],
         'events': ["RemoteBackend('ssh://y')",
                    "hostcheck.preflight('ssh://y')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `ssh://y`\n'
                 '• Nothing answered at `ssh://y` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'single', 'empty', '/hosts check'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['Usage: `/hosts check <endpoint>` — for example `/hosts check '
                 'ssh://user@10.0.0.5`'],
         'raised': None},
    ('telegram', 'none', 'empty', '/groups'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['No container groups configured yet. Create one in the Web UI '
                 '→ Groups.'],
         'raised': None},
    ('telegram', 'none', 'empty', '/groups @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `@nas`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'empty', '/groups @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `@all`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'empty', '/groups media'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `media`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'empty', '/groups vpn'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `vpn`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'empty', '/groups MEDIA VPN'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `MEDIA VPN`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'empty', '/groups nasgrp'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'empty', '/groups nasgrp @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp @nas`. Try /groups to list '
                 'them.'],
         'raised': None},
    ('telegram', 'none', 'empty', '/groups nasgrp @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp @all`. Try /groups to list '
                 'them.'],
         'raised': None},
    ('telegram', 'none', 'empty', '/groups solo'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `solo`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'empty', '/groups pair'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `pair`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'empty', '/groups nope'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nope`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'empty', '/groups a'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `a`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'empty', '/groups noname'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `noname`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'empty', '/groups No members'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `No members`. Try /groups to list '
                 'them.'],
         'raised': None},
    ('telegram', 'none', 'empty', '/groups blank'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `blank`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'empty', '/groups Null'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `Null`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'empty', '/groups empty'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `empty`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'empty', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 No container events recorded yet. Health flips, non-zero '
                 'exits, OOM kills and crash-restarts will show up here.'],
         'raised': None},
    ('telegram', 'none', 'empty', '/settings'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚙️ *Current Settings*\n'
                 '\n'
                 '🗓️ Schedule: `0 18 * * *`\n'
                 '🌍 Language: `en`\n'
                 '🔄 Auto-Selfupdate: OFF\n'
                 '🔍 Debug: OFF\n'
                 '🚫 Exclude: `-`\n'
                 '📌 Pinned: `-`\n'
                 '⚡ Auto-Update: `-`'],
         'raised': None},
    ('telegram', 'none', 'empty', '/hosts'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['This instance manages a single host.'],
         'raised': None},
    ('telegram', 'none', 'empty', '/hosts check nas'):
        {'escapes': [],
         'events': ["RemoteBackend('nas')", "hostcheck.preflight('nas')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `nas`\n'
                 '• Nothing answered at `nas` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'none', 'empty', '/hosts check NAS'):
        {'escapes': [],
         'events': ["RemoteBackend('NAS')", "hostcheck.preflight('NAS')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `NAS`\n'
                 '• Nothing answered at `NAS` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'none', 'empty', '/hosts check local'):
        {'escapes': [],
         'events': ["RemoteBackend('local')", "hostcheck.preflight('local')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `local`\n'
                 '• Nothing answered at `local` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'none', 'empty', '/hosts check ssh://y'):
        {'escapes': [],
         'events': ["RemoteBackend('ssh://y')",
                    "hostcheck.preflight('ssh://y')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `ssh://y`\n'
                 '• Nothing answered at `ssh://y` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'none', 'empty', '/hosts check'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['Usage: `/hosts check <endpoint>` — for example `/hosts check '
                 'ssh://user@10.0.0.5`'],
         'raised': None},
    ('discord', 'multi', 'empty', '/groups'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container groups**\n'
                 'No container groups configured. @local\n'
                 'No container groups configured. @nas\n'
                 'No container groups configured. @dead\n'
                 'No container groups configured. @refused\n'
                 'No container groups configured. @flaky  []'],
         'raised': None},
    ('discord', 'multi', 'empty', '/groups host:nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container groups**\n'
                 'No container groups configured. @local\n'
                 'No container groups configured. @nas\n'
                 'No container groups configured. @dead\n'
                 'No container groups configured. @refused\n'
                 'No container groups configured. @flaky  []'],
         'raised': None},
    ('discord', 'multi', 'empty', '/groups host:all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container groups**\n'
                 'No container groups configured. @local\n'
                 'No container groups configured. @nas\n'
                 'No container groups configured. @dead\n'
                 'No container groups configured. @refused\n'
                 'No container groups configured. @flaky  []'],
         'raised': None},
    ('discord', 'multi', 'empty', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🩺 No container events recorded yet. Health flips, '
                 'non-zero exits, OOM kills and crash-restarts will show up '
                 'here.  []'],
         'raised': None},
    ('discord', 'multi', 'empty', '/settings'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Settings**\n'
                 '🗓️ Schedule: `0 18 * * *`\n'
                 '🌍 Language: `en`\n'
                 '🔄 Auto-selfupdate: off\n'
                 '🔍 Debug: off\n'
                 '🚫 Excluded: `-`\n'
                 '📌 Pinned: `-`\n'
                 '⚡ Auto-update: `-`\n'
                 '🖧 Hosts: `local, nas, dead, refused, flaky`\n'
                 '🔧 Maintenance: off  []'],
         'raised': None},
    ('discord', 'multi', 'empty', '/hosts'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Managed hosts**\n'
                 '• `local` — local\n'
                 '• `nas` — ssh://nas\n'
                 '• `dead` — ssh://dead\n'
                 '• `refused` — ssh://refused\n'
                 '• `flaky` — ssh://flaky  []'],
         'raised': None},
    ('discord', 'multi', 'empty', '/hosts check:nas'):
        # Changed on purpose in F1: a managed host's name dials its
        # endpoint, as Telegram's /hosts check does (A04).
        {'escapes': [],
         'events': ["RemoteBackend('ssh://nas')",
                    "hostcheck.preflight('ssh://nas')"],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🔎 **Pre-flight for** `ssh://nas`\n'
                 '• Nothing answered at `ssh://nas` — stand-in: not dialled  '
                 '[]'],
         'raised': None},
    ('discord', 'multi', 'empty', '/hosts check:ssh://y'):
        {'escapes': [],
         'events': ["RemoteBackend('ssh://y')",
                    "hostcheck.preflight('ssh://y')"],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🔎 **Pre-flight for** `ssh://y`\n'
                 '• Nothing answered at `ssh://y` — stand-in: not dialled  []'],
         'raised': None},
    ('discord', 'one', 'empty', '/groups'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container groups**\n'
                 'No container groups configured.  []'],
         'raised': None},
    ('discord', 'one', 'empty', '/groups host:nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container groups**\n'
                 'No container groups configured.  []'],
         'raised': None},
    ('discord', 'one', 'empty', '/groups host:all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container groups**\n'
                 'No container groups configured.  []'],
         'raised': None},
    ('discord', 'one', 'empty', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🩺 No container events recorded yet. Health flips, '
                 'non-zero exits, OOM kills and crash-restarts will show up '
                 'here.  []'],
         'raised': None},
    ('discord', 'one', 'empty', '/settings'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Settings**\n'
                 '🗓️ Schedule: `0 18 * * *`\n'
                 '🌍 Language: `en`\n'
                 '🔄 Auto-selfupdate: off\n'
                 '🔍 Debug: off\n'
                 '🚫 Excluded: `-`\n'
                 '📌 Pinned: `-`\n'
                 '⚡ Auto-update: `-`\n'
                 '🔧 Maintenance: off  []'],
         'raised': None},
    ('discord', 'one', 'empty', '/hosts'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> This instance manages a single host.  []'],
         'raised': None},
    ('discord', 'one', 'empty', '/hosts check:nas'):
        {'escapes': [],
         'events': ["RemoteBackend('nas')", "hostcheck.preflight('nas')"],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🔎 **Pre-flight for** `nas`\n'
                 '• Nothing answered at `nas` — stand-in: not dialled  []'],
         'raised': None},
    ('discord', 'one', 'empty', '/hosts check:ssh://y'):
        {'escapes': [],
         'events': ["RemoteBackend('ssh://y')",
                    "hostcheck.preflight('ssh://y')"],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🔎 **Pre-flight for** `ssh://y`\n'
                 '• Nothing answered at `ssh://y` — stand-in: not dialled  []'],
         'raised': None},
    ('web', 'multi', 'empty', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="empty">\n'
                 '  <div class="empty-icon">🩺</div>\n'
                 '  <div class="empty-title">No events recorded</div>\n'
                 '  <div class="empty-hint">Health flips, non-zero exits, OOM '
                 'kills and crash-restarts will show up here.</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('web', 'one', 'empty', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="empty">\n'
                 '  <div class="empty-icon">🩺</div>\n'
                 '  <div class="empty-title">No events recorded</div>\n'
                 '  <div class="empty-hint">Health flips, non-zero exits, OOM '
                 'kills and crash-restarts will show up here.</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('telegram', 'multi', 'full', '/groups'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*Container Groups*\n'
                 '\n'
                 '• `Media VPN` (3) 🔁\n'
                 '  👑 `web` → `sonarr`, `db`\n'
                 '\n'
                 '• `Solo` (1)\n'
                 '  `webdav`\n'
                 '\n'
                 '• `Pair` (2)\n'
                 '  👑 `gluetun` → `pihole`\n'
                 '\n'
                 '_Use /groups <name> for details._',
                 '*Container Groups*\n'
                 '\n'
                 '• `NAS Group` (2) 🔁\n'
                 '  👑 `web` → `media`\n'
                 '\n'
                 '_Use /groups <name> for details._ @nas',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @dead',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @refused',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @flaky'],
         'raised': None},
    ('telegram', 'multi', 'full', '/groups @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*Container Groups*\n'
                 '\n'
                 '• `NAS Group` (2) 🔁\n'
                 '  👑 `web` → `media`\n'
                 '\n'
                 '_Use /groups <name> for details._ @nas'],
         'raised': None},
    ('telegram', 'multi', 'full', '/groups @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*Container Groups*\n'
                 '\n'
                 '• `Media VPN` (3) 🔁\n'
                 '  👑 `web` → `sonarr`, `db`\n'
                 '\n'
                 '• `Solo` (1)\n'
                 '  `webdav`\n'
                 '\n'
                 '• `Pair` (2)\n'
                 '  👑 `gluetun` → `pihole`\n'
                 '\n'
                 '_Use /groups <name> for details._',
                 '*Container Groups*\n'
                 '\n'
                 '• `NAS Group` (2) 🔁\n'
                 '  👑 `web` → `media`\n'
                 '\n'
                 '_Use /groups <name> for details._ @nas',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @dead',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @refused',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @flaky'],
         'raised': None},
    ('telegram', 'multi', 'full', '/groups media'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: Media VPN*\n'
                 '🔁 restart-dependents: *on* — updating the head restarts the '
                 'others\n'
                 '\n'
                 '🟢 `web` 👑\n'
                 '⚪ `sonarr`\n'
                 '🟢 `db`  [1 buttons]'],
         'raised': None},
    ('telegram', 'multi', 'full', '/groups vpn'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: Media VPN*\n'
                 '🔁 restart-dependents: *on* — updating the head restarts the '
                 'others\n'
                 '\n'
                 '🟢 `web` 👑\n'
                 '⚪ `sonarr`\n'
                 '🟢 `db`  [1 buttons]'],
         'raised': None},
    ('telegram', 'multi', 'full', '/groups MEDIA VPN'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: Media VPN*\n'
                 '🔁 restart-dependents: *on* — updating the head restarts the '
                 'others\n'
                 '\n'
                 '🟢 `web` 👑\n'
                 '⚪ `sonarr`\n'
                 '🟢 `db`  [1 buttons]'],
         'raised': None},
    ('telegram', 'multi', 'full', '/groups nasgrp'):
        {'escapes': [],
         'events': [],
         'hosts': {'nas': 'ps --format t=10'},
         'out': ['*Group: NAS Group*\n'
                 '🔁 restart-dependents: *on* — updating the head restarts the '
                 'others\n'
                 '\n'
                 '🟢 `web` 👑\n'
                 '🟢 `media` @nas'],
         'raised': None},
    ('telegram', 'multi', 'full', '/groups nasgrp @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {'nas': 'ps --format t=10'},
         'out': ['*Group: NAS Group*\n'
                 '🔁 restart-dependents: *on* — updating the head restarts the '
                 'others\n'
                 '\n'
                 '🟢 `web` 👑\n'
                 '🟢 `media` @nas'],
         'raised': None},
    ('telegram', 'multi', 'full', '/groups nasgrp @all'):
        {'escapes': [],
         'events': [],
         'hosts': {'nas': 'ps --format t=10'},
         'out': ['*Group: NAS Group*\n'
                 '🔁 restart-dependents: *on* — updating the head restarts the '
                 'others\n'
                 '\n'
                 '🟢 `web` 👑\n'
                 '🟢 `media` @nas'],
         'raised': None},
    ('telegram', 'multi', 'full', '/groups solo'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: Solo*\nrestart-dependents: off\n\n⚪ `webdav`'],
         'raised': None},
    ('telegram', 'multi', 'full', '/groups pair'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: Pair*\n'
                 'restart-dependents: off\n'
                 '\n'
                 '⚪ `gluetun` 👑\n'
                 '⚪ `pihole`'],
         'raised': None},
    ('telegram', 'multi', 'full', '/groups nope'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nope`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'full', '/groups a'):
        {'escapes': [],
         'events': [],
         'hosts': {'nas': 'ps --format t=10'},
         'out': ['*Group: NAS Group*\n'
                 '🔁 restart-dependents: *on* — updating the head restarts the '
                 'others\n'
                 '\n'
                 '🟢 `web` 👑\n'
                 '🟢 `media` @nas'],
         'raised': None},
    ('telegram', 'multi', 'full', '/groups noname'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `noname`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'full', '/groups No members'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `No members`. Try /groups to list '
                 'them.'],
         'raised': None},
    ('telegram', 'multi', 'full', '/groups blank'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `blank`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'full', '/groups Null'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `Null`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'full', '/groups empty'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `empty`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'full', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 Last 15 container events:\n'
                 '`2026-11-02 09:00:00` 💥 cache exited with code 9.\n'
                 '`2026-11-01 08:00:00` 🧠 web was OOM-killed (exit code 8) — '
                 'it ran out of memory. Consider raising its memory limit.\n'
                 '`2026-11-09 07:00:00` 💥 db exited with code 7.\n'
                 '`2026-11-08 06:00:00` 💥 web exited with code 6.\n'
                 '`2026-11-07 05:00:00` 🩺 db turned UNHEALTHY (health was: '
                 'starting).\n'
                 '`2026-11-06 04:00:00` 💥 web exited with code 5.\n'
                 '`2026-11-05 03:00:00` 💥 db exited with code 4.\n'
                 '`2026-11-04 02:00:00` 💚 web is healthy again.\n'
                 '`2026-11-03 01:00:00` 🧠 media was OOM-killed (exit code 9) — '
                 'it ran out of memory. Consider raising its memory limit.\n'
                 '`2026-11-02 00:00:00` 💥 media exited with code 3.\n'
                 '`2026-11-01 09:00:00` 🩺 web turned UNHEALTHY (health was: '
                 '—).\n'
                 '`2026-11-09 08:00:00` exited: db\n'
                 '`2026-11-08 07:00:00` 💥 web exited with code —.\n'
                 '`2026-11-07 06:00:00` monitor_weird_kind\n'
                 '`2026-11-06 05:00:00` monitor_'],
         'raised': None},
    ('telegram', 'multi', 'full', '/settings'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚙️ *Current Settings*\n'
                 '\n'
                 '🗓️ Schedule: `15 4 * * 1`\n'
                 '🌍 Language: `en`\n'
                 '🔄 Auto-Selfupdate: ON ✅\n'
                 '🔍 Debug: ON 🔍\n'
                 '🚫 Exclude: `x1, x2`\n'
                 '📌 Pinned: `nas/web, db, web`\n'
                 '⚡ Auto-Update: `nas/media, webdav, db`'],
         'raised': None},
    ('telegram', 'multi', 'full', '/hosts'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🖥 *Managed hosts*\n'
                 '• `local` — `local`\n'
                 '• `nas` — `ssh://nas`\n'
                 '• `dead` — `ssh://dead`\n'
                 '• `refused` — `ssh://refused`\n'
                 '• `flaky` — `ssh://flaky`'],
         'raised': None},
    ('telegram', 'multi', 'full', '/hosts check nas'):
        {'escapes': [],
         'events': ["RemoteBackend('ssh://nas')",
                    "hostcheck.preflight('ssh://nas')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `ssh://nas`\n'
                 '• Nothing answered at `ssh://nas` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'multi', 'full', '/hosts check NAS'):
        {'escapes': [],
         'events': ["RemoteBackend('ssh://nas')",
                    "hostcheck.preflight('ssh://nas')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `ssh://nas`\n'
                 '• Nothing answered at `ssh://nas` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'multi', 'full', '/hosts check local'):
        {'escapes': [],
         'events': ["RemoteBackend('local')", "hostcheck.preflight('local')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `local`\n'
                 '• Nothing answered at `local` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'multi', 'full', '/hosts check ssh://y'):
        {'escapes': [],
         'events': ["RemoteBackend('ssh://y')",
                    "hostcheck.preflight('ssh://y')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `ssh://y`\n'
                 '• Nothing answered at `ssh://y` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'multi', 'full', '/hosts check'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['Usage: `/hosts check <endpoint>` — for example `/hosts check '
                 'ssh://user@10.0.0.5`'],
         'raised': None},
    ('telegram', 'single', 'full', '/groups'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*Container Groups*\n'
                 '\n'
                 '• `Media VPN` (3) 🔁\n'
                 '  👑 `web` → `sonarr`, `db`\n'
                 '\n'
                 '• `Solo` (1)\n'
                 '  `webdav`\n'
                 '\n'
                 '• `Pair` (2)\n'
                 '  👑 `gluetun` → `pihole`\n'
                 '\n'
                 '_Use /groups <name> for details._'],
         'raised': None},
    ('telegram', 'single', 'full', '/groups @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `@nas`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'full', '/groups @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `@all`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'full', '/groups media'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: Media VPN*\n'
                 '🔁 restart-dependents: *on* — updating the head restarts the '
                 'others\n'
                 '\n'
                 '🟢 `web` 👑\n'
                 '⚪ `sonarr`\n'
                 '🟢 `db`  [1 buttons]'],
         'raised': None},
    ('telegram', 'single', 'full', '/groups vpn'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: Media VPN*\n'
                 '🔁 restart-dependents: *on* — updating the head restarts the '
                 'others\n'
                 '\n'
                 '🟢 `web` 👑\n'
                 '⚪ `sonarr`\n'
                 '🟢 `db`  [1 buttons]'],
         'raised': None},
    ('telegram', 'single', 'full', '/groups MEDIA VPN'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: Media VPN*\n'
                 '🔁 restart-dependents: *on* — updating the head restarts the '
                 'others\n'
                 '\n'
                 '🟢 `web` 👑\n'
                 '⚪ `sonarr`\n'
                 '🟢 `db`  [1 buttons]'],
         'raised': None},
    ('telegram', 'single', 'full', '/groups nasgrp'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'full', '/groups nasgrp @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp @nas`. Try /groups to list '
                 'them.'],
         'raised': None},
    ('telegram', 'single', 'full', '/groups nasgrp @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp @all`. Try /groups to list '
                 'them.'],
         'raised': None},
    ('telegram', 'single', 'full', '/groups solo'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: Solo*\nrestart-dependents: off\n\n⚪ `webdav`'],
         'raised': None},
    ('telegram', 'single', 'full', '/groups pair'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: Pair*\n'
                 'restart-dependents: off\n'
                 '\n'
                 '⚪ `gluetun` 👑\n'
                 '⚪ `pihole`'],
         'raised': None},
    ('telegram', 'single', 'full', '/groups nope'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nope`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'full', '/groups a'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `a`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'full', '/groups noname'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `noname`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'full', '/groups No members'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `No members`. Try /groups to list '
                 'them.'],
         'raised': None},
    ('telegram', 'single', 'full', '/groups blank'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `blank`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'full', '/groups Null'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `Null`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'full', '/groups empty'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `empty`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'full', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 Last 15 container events:\n'
                 '`2026-11-02 09:00:00` 💥 cache exited with code 9.\n'
                 '`2026-11-01 08:00:00` 🧠 web was OOM-killed (exit code 8) — '
                 'it ran out of memory. Consider raising its memory limit.\n'
                 '`2026-11-09 07:00:00` 💥 db exited with code 7.\n'
                 '`2026-11-08 06:00:00` 💥 web exited with code 6.\n'
                 '`2026-11-07 05:00:00` 🩺 db turned UNHEALTHY (health was: '
                 'starting).\n'
                 '`2026-11-06 04:00:00` 💥 web exited with code 5.\n'
                 '`2026-11-05 03:00:00` 💥 db exited with code 4.\n'
                 '`2026-11-04 02:00:00` 💚 web is healthy again.\n'
                 '`2026-11-03 01:00:00` 🧠 media was OOM-killed (exit code 9) — '
                 'it ran out of memory. Consider raising its memory limit.\n'
                 '`2026-11-02 00:00:00` 💥 media exited with code 3.\n'
                 '`2026-11-01 09:00:00` 🩺 web turned UNHEALTHY (health was: '
                 '—).\n'
                 '`2026-11-09 08:00:00` exited: db\n'
                 '`2026-11-08 07:00:00` 💥 web exited with code —.\n'
                 '`2026-11-07 06:00:00` monitor_weird_kind\n'
                 '`2026-11-06 05:00:00` monitor_'],
         'raised': None},
    ('telegram', 'single', 'full', '/settings'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚙️ *Current Settings*\n'
                 '\n'
                 '🗓️ Schedule: `15 4 * * 1`\n'
                 '🌍 Language: `en`\n'
                 '🔄 Auto-Selfupdate: ON ✅\n'
                 '🔍 Debug: ON 🔍\n'
                 '🚫 Exclude: `x1, x2`\n'
                 '📌 Pinned: `db, web`\n'
                 '⚡ Auto-Update: `webdav, db`'],
         'raised': None},
    ('telegram', 'single', 'full', '/hosts'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['This instance manages a single host.'],
         'raised': None},
    ('telegram', 'single', 'full', '/hosts check nas'):
        {'escapes': [],
         'events': ["RemoteBackend('nas')", "hostcheck.preflight('nas')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `nas`\n'
                 '• Nothing answered at `nas` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'single', 'full', '/hosts check NAS'):
        {'escapes': [],
         'events': ["RemoteBackend('NAS')", "hostcheck.preflight('NAS')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `NAS`\n'
                 '• Nothing answered at `NAS` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'single', 'full', '/hosts check local'):
        {'escapes': [],
         'events': ["RemoteBackend('local')", "hostcheck.preflight('local')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `local`\n'
                 '• Nothing answered at `local` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'single', 'full', '/hosts check ssh://y'):
        {'escapes': [],
         'events': ["RemoteBackend('ssh://y')",
                    "hostcheck.preflight('ssh://y')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `ssh://y`\n'
                 '• Nothing answered at `ssh://y` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'single', 'full', '/hosts check'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['Usage: `/hosts check <endpoint>` — for example `/hosts check '
                 'ssh://user@10.0.0.5`'],
         'raised': None},
    ('telegram', 'none', 'full', '/groups'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*Container Groups*\n'
                 '\n'
                 '• `Media VPN` (3) 🔁\n'
                 '  👑 `web` → `sonarr`, `db`\n'
                 '\n'
                 '• `Solo` (1)\n'
                 '  `webdav`\n'
                 '\n'
                 '• `Pair` (2)\n'
                 '  👑 `gluetun` → `pihole`\n'
                 '\n'
                 '_Use /groups <name> for details._'],
         'raised': None},
    ('telegram', 'none', 'full', '/groups @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `@nas`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'full', '/groups @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `@all`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'full', '/groups media'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: Media VPN*\n'
                 '🔁 restart-dependents: *on* — updating the head restarts the '
                 'others\n'
                 '\n'
                 '🟢 `web` 👑\n'
                 '⚪ `sonarr`\n'
                 '🟢 `db`  [1 buttons]'],
         'raised': None},
    ('telegram', 'none', 'full', '/groups vpn'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: Media VPN*\n'
                 '🔁 restart-dependents: *on* — updating the head restarts the '
                 'others\n'
                 '\n'
                 '🟢 `web` 👑\n'
                 '⚪ `sonarr`\n'
                 '🟢 `db`  [1 buttons]'],
         'raised': None},
    ('telegram', 'none', 'full', '/groups MEDIA VPN'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: Media VPN*\n'
                 '🔁 restart-dependents: *on* — updating the head restarts the '
                 'others\n'
                 '\n'
                 '🟢 `web` 👑\n'
                 '⚪ `sonarr`\n'
                 '🟢 `db`  [1 buttons]'],
         'raised': None},
    ('telegram', 'none', 'full', '/groups nasgrp'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'full', '/groups nasgrp @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp @nas`. Try /groups to list '
                 'them.'],
         'raised': None},
    ('telegram', 'none', 'full', '/groups nasgrp @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp @all`. Try /groups to list '
                 'them.'],
         'raised': None},
    ('telegram', 'none', 'full', '/groups solo'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: Solo*\nrestart-dependents: off\n\n⚪ `webdav`'],
         'raised': None},
    ('telegram', 'none', 'full', '/groups pair'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: Pair*\n'
                 'restart-dependents: off\n'
                 '\n'
                 '⚪ `gluetun` 👑\n'
                 '⚪ `pihole`'],
         'raised': None},
    ('telegram', 'none', 'full', '/groups nope'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nope`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'full', '/groups a'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `a`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'full', '/groups noname'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `noname`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'full', '/groups No members'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `No members`. Try /groups to list '
                 'them.'],
         'raised': None},
    ('telegram', 'none', 'full', '/groups blank'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `blank`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'full', '/groups Null'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `Null`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'full', '/groups empty'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `empty`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'full', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 Last 15 container events:\n'
                 '`2026-11-02 09:00:00` 💥 cache exited with code 9.\n'
                 '`2026-11-01 08:00:00` 🧠 web was OOM-killed (exit code 8) — '
                 'it ran out of memory. Consider raising its memory limit.\n'
                 '`2026-11-09 07:00:00` 💥 db exited with code 7.\n'
                 '`2026-11-08 06:00:00` 💥 web exited with code 6.\n'
                 '`2026-11-07 05:00:00` 🩺 db turned UNHEALTHY (health was: '
                 'starting).\n'
                 '`2026-11-06 04:00:00` 💥 web exited with code 5.\n'
                 '`2026-11-05 03:00:00` 💥 db exited with code 4.\n'
                 '`2026-11-04 02:00:00` 💚 web is healthy again.\n'
                 '`2026-11-03 01:00:00` 🧠 media was OOM-killed (exit code 9) — '
                 'it ran out of memory. Consider raising its memory limit.\n'
                 '`2026-11-02 00:00:00` 💥 media exited with code 3.\n'
                 '`2026-11-01 09:00:00` 🩺 web turned UNHEALTHY (health was: '
                 '—).\n'
                 '`2026-11-09 08:00:00` exited: db\n'
                 '`2026-11-08 07:00:00` 💥 web exited with code —.\n'
                 '`2026-11-07 06:00:00` monitor_weird_kind\n'
                 '`2026-11-06 05:00:00` monitor_'],
         'raised': None},
    ('telegram', 'none', 'full', '/settings'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚙️ *Current Settings*\n'
                 '\n'
                 '🗓️ Schedule: `15 4 * * 1`\n'
                 '🌍 Language: `en`\n'
                 '🔄 Auto-Selfupdate: ON ✅\n'
                 '🔍 Debug: ON 🔍\n'
                 '🚫 Exclude: `x1, x2`\n'
                 '📌 Pinned: `db, web`\n'
                 '⚡ Auto-Update: `webdav, db`'],
         'raised': None},
    ('telegram', 'none', 'full', '/hosts'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['This instance manages a single host.'],
         'raised': None},
    ('telegram', 'none', 'full', '/hosts check nas'):
        {'escapes': [],
         'events': ["RemoteBackend('nas')", "hostcheck.preflight('nas')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `nas`\n'
                 '• Nothing answered at `nas` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'none', 'full', '/hosts check NAS'):
        {'escapes': [],
         'events': ["RemoteBackend('NAS')", "hostcheck.preflight('NAS')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `NAS`\n'
                 '• Nothing answered at `NAS` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'none', 'full', '/hosts check local'):
        {'escapes': [],
         'events': ["RemoteBackend('local')", "hostcheck.preflight('local')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `local`\n'
                 '• Nothing answered at `local` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'none', 'full', '/hosts check ssh://y'):
        {'escapes': [],
         'events': ["RemoteBackend('ssh://y')",
                    "hostcheck.preflight('ssh://y')"],
         'hosts': {},
         'out': ['🔎 *Pre-flight for* `ssh://y`\n'
                 '• Nothing answered at `ssh://y` — stand-in: not dialled'],
         'raised': None},
    ('telegram', 'none', 'full', '/hosts check'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['Usage: `/hosts check <endpoint>` — for example `/hosts check '
                 'ssh://user@10.0.0.5`'],
         'raised': None},
    ('discord', 'multi', 'full', '/groups'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container groups**\n'
                 '• `Media VPN` (3) 🔁\n'
                 '  👑 `web` → `sonarr`, `db`\n'
                 '• `Solo` (1)\n'
                 '  `webdav`\n'
                 '• `Pair` (2)\n'
                 '  👑 `gluetun` → `pihole`\n'
                 '• `NAS Group` @nas (2) 🔁\n'
                 '  👑 `web` → `media`\n'
                 'No container groups configured. @dead\n'
                 'No container groups configured. @refused\n'
                 'No container groups configured. @flaky  []'],
         'raised': None},
    ('discord', 'multi', 'full', '/groups host:nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container groups**\n'
                 '• `Media VPN` (3) 🔁\n'
                 '  👑 `web` → `sonarr`, `db`\n'
                 '• `Solo` (1)\n'
                 '  `webdav`\n'
                 '• `Pair` (2)\n'
                 '  👑 `gluetun` → `pihole`\n'
                 '• `NAS Group` @nas (2) 🔁\n'
                 '  👑 `web` → `media`\n'
                 'No container groups configured. @dead\n'
                 'No container groups configured. @refused\n'
                 'No container groups configured. @flaky  []'],
         'raised': None},
    ('discord', 'multi', 'full', '/groups host:all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container groups**\n'
                 '• `Media VPN` (3) 🔁\n'
                 '  👑 `web` → `sonarr`, `db`\n'
                 '• `Solo` (1)\n'
                 '  `webdav`\n'
                 '• `Pair` (2)\n'
                 '  👑 `gluetun` → `pihole`\n'
                 '• `NAS Group` @nas (2) 🔁\n'
                 '  👑 `web` → `media`\n'
                 'No container groups configured. @dead\n'
                 'No container groups configured. @refused\n'
                 'No container groups configured. @flaky  []'],
         'raised': None},
    ('discord', 'multi', 'full', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container events**\n'
                 '`<ts>` **exited** `cache` (code=9)\n'
                 '`<ts>` **oom** `web` (code=8)\n'
                 '`<ts>` **exited** `db` (code=7)\n'
                 '`<ts>` **exited** `web` (code=6)\n'
                 '`<ts>` **unhealthy** `db` (prev=starting)\n'
                 '`<ts>` **exited** `web` (code=5)\n'
                 '`<ts>` **exited** `db` (code=4)\n'
                 '`<ts>` **recovered** `web`\n'
                 '`<ts>` **oom** …#0dca010916  []'],
         'raised': None},
    ('discord', 'multi', 'full', '/settings'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Settings**\n'
                 '🗓️ Schedule: `15 4 * * 1`\n'
                 '🌍 Language: `en`\n'
                 '🔄 Auto-selfupdate: on ✅\n'
                 '🔍 Debug: on ✅\n'
                 '🚫 Excluded: `x1, x2`\n'
                 '📌 Pinned: `db, nas/web, web`\n'
                 '⚡ Auto-update: `db, nas/media, webdav`\n'
                 '🖧 Hosts: `local, nas, dead, refused, flaky`\n'
                 '🔧 Maintenance: on ✅  []'],
         'raised': None},
    ('discord', 'multi', 'full', '/hosts'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Managed hosts**\n'
                 '• `local` — local\n'
                 '• `nas` — ssh://nas\n'
                 '• `dead` — ssh://dead\n'
                 '• `refused` — ssh://refused\n'
                 '• `flaky` — ssh://flaky  []'],
         'raised': None},
    ('discord', 'multi', 'full', '/hosts check:nas'):
        # Changed on purpose in F1: a managed host's name dials its
        # endpoint, as Telegram's /hosts check does (A04).
        {'escapes': [],
         'events': ["RemoteBackend('ssh://nas')",
                    "hostcheck.preflight('ssh://nas')"],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🔎 **Pre-flight for** `ssh://nas`\n'
                 '• Nothing answered at `ssh://nas` — stand-in: not dialled  '
                 '[]'],
         'raised': None},
    ('discord', 'multi', 'full', '/hosts check:ssh://y'):
        {'escapes': [],
         'events': ["RemoteBackend('ssh://y')",
                    "hostcheck.preflight('ssh://y')"],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🔎 **Pre-flight for** `ssh://y`\n'
                 '• Nothing answered at `ssh://y` — stand-in: not dialled  []'],
         'raised': None},
    ('discord', 'one', 'full', '/groups'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container groups**\n'
                 '• `Media VPN` (3) 🔁\n'
                 '  👑 `web` → `sonarr`, `db`\n'
                 '• `Solo` (1)\n'
                 '  `webdav`\n'
                 '• `Pair` (2)\n'
                 '  👑 `gluetun` → `pihole`  []'],
         'raised': None},
    ('discord', 'one', 'full', '/groups host:nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container groups**\n'
                 '• `Media VPN` (3) 🔁\n'
                 '  👑 `web` → `sonarr`, `db`\n'
                 '• `Solo` (1)\n'
                 '  `webdav`\n'
                 '• `Pair` (2)\n'
                 '  👑 `gluetun` → `pihole`  []'],
         'raised': None},
    ('discord', 'one', 'full', '/groups host:all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container groups**\n'
                 '• `Media VPN` (3) 🔁\n'
                 '  👑 `web` → `sonarr`, `db`\n'
                 '• `Solo` (1)\n'
                 '  `webdav`\n'
                 '• `Pair` (2)\n'
                 '  👑 `gluetun` → `pihole`  []'],
         'raised': None},
    ('discord', 'one', 'full', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container events**\n'
                 '`<ts>` **exited** `cache` (code=9)\n'
                 '`<ts>` **oom** `web` (code=8)\n'
                 '`<ts>` **exited** `db` (code=7)\n'
                 '`<ts>` **exited** `web` (code=6)\n'
                 '`<ts>` **unhealthy** `db` (prev=starting)\n'
                 '`<ts>` **exited** `web` (code=5)\n'
                 '`<ts>` **exited** `db` (code=4)\n'
                 '`<ts>` **recovered** `web`\n'
                 '`<ts>` **oom** …#0dca010916  []'],
         'raised': None},
    ('discord', 'one', 'full', '/settings'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Settings**\n'
                 '🗓️ Schedule: `15 4 * * 1`\n'
                 '🌍 Language: `en`\n'
                 '🔄 Auto-selfupdate: on ✅\n'
                 '🔍 Debug: on ✅\n'
                 '🚫 Excluded: `x1, x2`\n'
                 '📌 Pinned: `db, web`\n'
                 '⚡ Auto-update: `db, webdav`\n'
                 '🔧 Maintenance: on ✅  []'],
         'raised': None},
    ('discord', 'one', 'full', '/hosts'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> This instance manages a single host.  []'],
         'raised': None},
    ('discord', 'one', 'full', '/hosts check:nas'):
        {'escapes': [],
         'events': ["RemoteBackend('nas')", "hostcheck.preflight('nas')"],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🔎 **Pre-flight for** `nas`\n'
                 '• Nothing answered at `nas` — stand-in: not dialled  []'],
         'raised': None},
    ('discord', 'one', 'full', '/hosts check:ssh://y'):
        {'escapes': [],
         'events': ["RemoteBackend('ssh://y')",
                    "hostcheck.preflight('ssh://y')"],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🔎 **Pre-flight for** `ssh://y`\n'
                 '• Nothing answered at `ssh://y` — stand-in: not dialled  []'],
         'raised': None},
    ('web', 'multi', 'full', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="table-scroll"><table>\n'
                 '<tr><th>Date</th><th>Name</th><th>Detail</th></tr>\n'
                 '<tr>\n'
                 '<td>2026-11-02 09:00:00</td>\n'
                 '<td>cache</td>\n'
                 '<td style="font-size:12px">💥 cache exited with code 9.</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-01 08:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">🧠 web was OOM-killed (exit code '
                 '8) — it ran out of memory. Consider raising its memory '
                 'limit.</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-09 07:00:00</td>\n'
                 '<td>db</td>\n'
                 '<td style="font-size:12px">💥 db exited with code 7.</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-08 06:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">💥 web exited with code 6.</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-07 05:00:00</td>\n'
                 '<td>db</td>\n'
                 '<td style="font-size:12px">🩺 db turned UNHEALTHY (health '
                 'was: starting).</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-06 04:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">💥 web exited with code 5.</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-05 03:00:00</td>\n'
                 '<td>db</td>\n'
                 '<td style="font-size:12px">💥 db exited with code 4.</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-04 02:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">💚 web is healthy again.</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-03 01:00:00</td>\n'
                 '<td>media</td>\n'
                 '<td style="font-size:12px">🧠 media was OOM-killed (exit code '
                 '9) — it ran out of memory. Consider raising its memory '
                 'limit.<div class="event-res"><div>Host load (1 min / cores): '
                 '1.5</div><div>media itself, in the check right after: 512 '
                 'MB</div><div>Top CPU in the check right after: nothing was '
                 'above 3% of one core.</div></div></td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-02 00:00:00</td>\n'
                 '<td>media</td>\n'
                 '<td style="font-size:12px">💥 media exited with code 3.</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-01 09:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">🩺 web turned UNHEALTHY (health '
                 'was: —).</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-09 08:00:00</td>\n'
                 '<td>db</td>\n'
                 '<td style="font-size:12px">exited: db</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-08 07:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">💥 web exited with code —.</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-07 06:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">monitor_weird_kind</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-06 05:00:00</td>\n'
                 '<td>db</td>\n'
                 '<td style="font-size:12px">monitor_</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-05 04:00:00</td>\n'
                 '<td></td>\n'
                 '<td style="font-size:12px">🔁 ? crashed (exit 2) and was '
                 'restarted by its restart policy at — (restart #3).</td>\n'
                 '</tr><tr>\n'
                 '<td></td>\n'
                 '<td>cache</td>\n'
                 '<td style="font-size:12px">💚 cache is healthy again.</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-03 02:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">🧠 web was OOM-killed (exit code '
                 '137) — it ran out of memory. Consider raising its memory '
                 'limit.<div class="event-res"><div>Host memory (used/total): '
                 '92%</div><div>Top memory when it died: web 1.2 GB, db 300 '
                 'MB</div><div>Top CPU when it died: web 80%</div><div>⚠️ The '
                 'kernel OOM-killed it — this was memory.</div></div></td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-02 01:00:00</td>\n'
                 '<td>db</td>\n'
                 '<td style="font-size:12px">🩺 db turned UNHEALTHY (health '
                 'was: healthy).</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-01 00:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">💥 web exited with code 1.</td>\n'
                 '</tr>\n'
                 '</table></div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('web', 'one', 'full', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="table-scroll"><table>\n'
                 '<tr><th>Date</th><th>Name</th><th>Detail</th></tr>\n'
                 '<tr>\n'
                 '<td>2026-11-02 09:00:00</td>\n'
                 '<td>cache</td>\n'
                 '<td style="font-size:12px">💥 cache exited with code 9.</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-01 08:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">🧠 web was OOM-killed (exit code '
                 '8) — it ran out of memory. Consider raising its memory '
                 'limit.</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-09 07:00:00</td>\n'
                 '<td>db</td>\n'
                 '<td style="font-size:12px">💥 db exited with code 7.</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-08 06:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">💥 web exited with code 6.</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-07 05:00:00</td>\n'
                 '<td>db</td>\n'
                 '<td style="font-size:12px">🩺 db turned UNHEALTHY (health '
                 'was: starting).</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-06 04:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">💥 web exited with code 5.</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-05 03:00:00</td>\n'
                 '<td>db</td>\n'
                 '<td style="font-size:12px">💥 db exited with code 4.</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-04 02:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">💚 web is healthy again.</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-03 01:00:00</td>\n'
                 '<td>media</td>\n'
                 '<td style="font-size:12px">🧠 media was OOM-killed (exit code '
                 '9) — it ran out of memory. Consider raising its memory '
                 'limit.<div class="event-res"><div>Host load (1 min / cores): '
                 '1.5</div><div>media itself, in the check right after: 512 '
                 'MB</div><div>Top CPU in the check right after: nothing was '
                 'above 3% of one core.</div></div></td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-02 00:00:00</td>\n'
                 '<td>media</td>\n'
                 '<td style="font-size:12px">💥 media exited with code 3.</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-01 09:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">🩺 web turned UNHEALTHY (health '
                 'was: —).</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-09 08:00:00</td>\n'
                 '<td>db</td>\n'
                 '<td style="font-size:12px">exited: db</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-08 07:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">💥 web exited with code —.</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-07 06:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">monitor_weird_kind</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-06 05:00:00</td>\n'
                 '<td>db</td>\n'
                 '<td style="font-size:12px">monitor_</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-05 04:00:00</td>\n'
                 '<td></td>\n'
                 '<td style="font-size:12px">🔁 ? crashed (exit 2) and was '
                 'restarted by its restart policy at — (restart #3).</td>\n'
                 '</tr><tr>\n'
                 '<td></td>\n'
                 '<td>cache</td>\n'
                 '<td style="font-size:12px">💚 cache is healthy again.</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-03 02:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">🧠 web was OOM-killed (exit code '
                 '137) — it ran out of memory. Consider raising its memory '
                 'limit.<div class="event-res"><div>Host memory (used/total): '
                 '92%</div><div>Top memory when it died: web 1.2 GB, db 300 '
                 'MB</div><div>Top CPU when it died: web 80%</div><div>⚠️ The '
                 'kernel OOM-killed it — this was memory.</div></div></td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-02 01:00:00</td>\n'
                 '<td>db</td>\n'
                 '<td style="font-size:12px">🩺 db turned UNHEALTHY (health '
                 'was: healthy).</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-01 00:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">💥 web exited with code 1.</td>\n'
                 '</tr>\n'
                 '</table></div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('telegram', 'multi', 'groups_odd', '/groups'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*Container Groups*\n'
                 '\n'
                 '• `noname` (2) 🔁\n'
                 '  👑 `web` → `db`\n'
                 '\n'
                 '• `` (1)\n'
                 '  `webdav`\n'
                 '\n'
                 '_Use /groups <name> for details._',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @nas',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @dead',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @refused',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @flaky'],
         'raised': None},
    ('telegram', 'multi', 'groups_odd', '/groups @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @nas'],
         'raised': None},
    ('telegram', 'multi', 'groups_odd', '/groups @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*Container Groups*\n'
                 '\n'
                 '• `noname` (2) 🔁\n'
                 '  👑 `web` → `db`\n'
                 '\n'
                 '• `` (1)\n'
                 '  `webdav`\n'
                 '\n'
                 '_Use /groups <name> for details._',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @nas',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @dead',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @refused',
                 'No container groups configured yet. Create one in the Web UI '
                 '→ Groups. @flaky'],
         'raised': None},
    ('telegram', 'multi', 'groups_odd', '/groups media'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `media`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'groups_odd', '/groups vpn'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `vpn`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'groups_odd', '/groups MEDIA VPN'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `MEDIA VPN`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'groups_odd', '/groups nasgrp'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'groups_odd', '/groups nasgrp @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'groups_odd', '/groups nasgrp @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'groups_odd', '/groups solo'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `solo`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'groups_odd', '/groups pair'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `pair`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'groups_odd', '/groups nope'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nope`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'groups_odd', '/groups a'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `a`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'groups_odd', '/groups noname'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: noname*\n'
                 '🔁 restart-dependents: *on* — updating the head restarts the '
                 'others\n'
                 '\n'
                 '🟢 `web` 👑\n'
                 '🟢 `db`  [1 buttons]'],
         'raised': None},
    ('telegram', 'multi', 'groups_odd', '/groups No members'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `No members`. Try /groups to list '
                 'them.'],
         'raised': None},
    ('telegram', 'multi', 'groups_odd', '/groups blank'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: *\nrestart-dependents: off\n\n⚪ `webdav`'],
         'raised': None},
    ('telegram', 'multi', 'groups_odd', '/groups Null'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `Null`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'multi', 'groups_odd', '/groups empty'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `empty`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'groups_odd', '/groups'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*Container Groups*\n'
                 '\n'
                 '• `noname` (2) 🔁\n'
                 '  👑 `web` → `db`\n'
                 '\n'
                 '• `` (1)\n'
                 '  `webdav`\n'
                 '\n'
                 '• `No members` (0)\n'
                 '  —\n'
                 '\n'
                 '• `Null` (0)\n'
                 '  —\n'
                 '\n'
                 '• `Empty` (0)\n'
                 '  —\n'
                 '\n'
                 '_Use /groups <name> for details._'],
         'raised': None},
    ('telegram', 'single', 'groups_odd', '/groups @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `@nas`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'groups_odd', '/groups @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `@all`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'groups_odd', '/groups media'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `media`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'groups_odd', '/groups vpn'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `vpn`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'groups_odd', '/groups MEDIA VPN'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `MEDIA VPN`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'groups_odd', '/groups nasgrp'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'groups_odd', '/groups nasgrp @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp @nas`. Try /groups to list '
                 'them.'],
         'raised': None},
    ('telegram', 'single', 'groups_odd', '/groups nasgrp @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp @all`. Try /groups to list '
                 'them.'],
         'raised': None},
    ('telegram', 'single', 'groups_odd', '/groups solo'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `solo`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'groups_odd', '/groups pair'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `pair`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'groups_odd', '/groups nope'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nope`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'groups_odd', '/groups a'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `a`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'single', 'groups_odd', '/groups noname'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: noname*\n'
                 '🔁 restart-dependents: *on* — updating the head restarts the '
                 'others\n'
                 '\n'
                 '🟢 `web` 👑\n'
                 '🟢 `db`  [1 buttons]'],
         'raised': None},
    ('telegram', 'single', 'groups_odd', '/groups No members'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: No members*\nrestart-dependents: off\n'],
         'raised': None},
    ('telegram', 'single', 'groups_odd', '/groups blank'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: *\nrestart-dependents: off\n\n⚪ `webdav`'],
         'raised': None},
    ('telegram', 'single', 'groups_odd', '/groups Null'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: Null*\nrestart-dependents: off\n'],
         'raised': None},
    ('telegram', 'single', 'groups_odd', '/groups empty'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: Empty*\nrestart-dependents: off\n'],
         'raised': None},
    ('telegram', 'none', 'groups_odd', '/groups'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['*Container Groups*\n'
                 '\n'
                 '• `noname` (2) 🔁\n'
                 '  👑 `web` → `db`\n'
                 '\n'
                 '• `` (1)\n'
                 '  `webdav`\n'
                 '\n'
                 '• `No members` (0)\n'
                 '  —\n'
                 '\n'
                 '• `Null` (0)\n'
                 '  —\n'
                 '\n'
                 '• `Empty` (0)\n'
                 '  —\n'
                 '\n'
                 '_Use /groups <name> for details._'],
         'raised': None},
    ('telegram', 'none', 'groups_odd', '/groups @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `@nas`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'groups_odd', '/groups @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `@all`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'groups_odd', '/groups media'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `media`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'groups_odd', '/groups vpn'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `vpn`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'groups_odd', '/groups MEDIA VPN'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `MEDIA VPN`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'groups_odd', '/groups nasgrp'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'groups_odd', '/groups nasgrp @nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp @nas`. Try /groups to list '
                 'them.'],
         'raised': None},
    ('telegram', 'none', 'groups_odd', '/groups nasgrp @all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nasgrp @all`. Try /groups to list '
                 'them.'],
         'raised': None},
    ('telegram', 'none', 'groups_odd', '/groups solo'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `solo`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'groups_odd', '/groups pair'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `pair`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'groups_odd', '/groups nope'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `nope`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'groups_odd', '/groups a'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['⚠️ No group matching `a`. Try /groups to list them.'],
         'raised': None},
    ('telegram', 'none', 'groups_odd', '/groups noname'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: noname*\n'
                 '🔁 restart-dependents: *on* — updating the head restarts the '
                 'others\n'
                 '\n'
                 '🟢 `web` 👑\n'
                 '🟢 `db`  [1 buttons]'],
         'raised': None},
    ('telegram', 'none', 'groups_odd', '/groups No members'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: No members*\nrestart-dependents: off\n'],
         'raised': None},
    ('telegram', 'none', 'groups_odd', '/groups blank'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: *\nrestart-dependents: off\n\n⚪ `webdav`'],
         'raised': None},
    ('telegram', 'none', 'groups_odd', '/groups Null'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: Null*\nrestart-dependents: off\n'],
         'raised': None},
    ('telegram', 'none', 'groups_odd', '/groups empty'):
        {'escapes': [],
         'events': [],
         'hosts': {'local': 'ps --format t=10'},
         'out': ['*Group: Empty*\nrestart-dependents: off\n'],
         'raised': None},
    ('discord', 'multi', 'groups_odd', '/groups'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container groups**\n'
                 '• `noname` (2) 🔁\n'
                 '  👑 `web` → `db`\n'
                 '• `` (1)\n'
                 '  `webdav`\n'
                 'No container groups configured. @nas\n'
                 'No container groups configured. @dead\n'
                 'No container groups configured. @refused\n'
                 'No container groups configured. @flaky  []'],
         'raised': None},
    ('discord', 'multi', 'groups_odd', '/groups host:nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container groups**\n'
                 '• `noname` (2) 🔁\n'
                 '  👑 `web` → `db`\n'
                 '• `` (1)\n'
                 '  `webdav`\n'
                 'No container groups configured. @nas\n'
                 'No container groups configured. @dead\n'
                 'No container groups configured. @refused\n'
                 'No container groups configured. @flaky  []'],
         'raised': None},
    ('discord', 'multi', 'groups_odd', '/groups host:all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container groups**\n'
                 '• `noname` (2) 🔁\n'
                 '  👑 `web` → `db`\n'
                 '• `` (1)\n'
                 '  `webdav`\n'
                 'No container groups configured. @nas\n'
                 'No container groups configured. @dead\n'
                 'No container groups configured. @refused\n'
                 'No container groups configured. @flaky  []'],
         'raised': None},
    ('discord', 'one', 'groups_odd', '/groups'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container groups**\n'
                 '• `noname` (2) 🔁\n'
                 '  👑 `web` → `db`\n'
                 '• `` (1)\n'
                 '  `webdav`\n'
                 '• `No members` (0)\n'
                 '  —\n'
                 '• `Null` (0)\n'
                 '  —\n'
                 '• `Empty` (0)\n'
                 '  —  []'],
         'raised': None},
    ('discord', 'one', 'groups_odd', '/groups host:nas'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container groups**\n'
                 '• `noname` (2) 🔁\n'
                 '  👑 `web` → `db`\n'
                 '• `` (1)\n'
                 '  `webdav`\n'
                 '• `No members` (0)\n'
                 '  —\n'
                 '• `Null` (0)\n'
                 '  —\n'
                 '• `Empty` (0)\n'
                 '  —  []'],
         'raised': None},
    ('discord', 'one', 'groups_odd', '/groups host:all'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container groups**\n'
                 '• `noname` (2) 🔁\n'
                 '  👑 `web` → `db`\n'
                 '• `` (1)\n'
                 '  `webdav`\n'
                 '• `No members` (0)\n'
                 '  —\n'
                 '• `Null` (0)\n'
                 '  —\n'
                 '• `Empty` (0)\n'
                 '  —  []'],
         'raised': None},
    ('telegram', 'multi', 'ev_three', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 Last 3 container events:\n'
                 '`2026-11-03 02:00:00` 🧠 web was OOM-killed (exit code 137) — '
                 'it ran out of memory. Consider raising its memory limit.\n'
                 '`2026-11-02 01:00:00` 🩺 db turned UNHEALTHY (health was: '
                 'healthy).\n'
                 '`2026-11-01 00:00:00` 💥 web exited with code 1.'],
         'raised': None},
    ('telegram', 'single', 'ev_three', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 Last 3 container events:\n'
                 '`2026-11-03 02:00:00` 🧠 web was OOM-killed (exit code 137) — '
                 'it ran out of memory. Consider raising its memory limit.\n'
                 '`2026-11-02 01:00:00` 🩺 db turned UNHEALTHY (health was: '
                 'healthy).\n'
                 '`2026-11-01 00:00:00` 💥 web exited with code 1.'],
         'raised': None},
    ('telegram', 'none', 'ev_three', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 Last 3 container events:\n'
                 '`2026-11-03 02:00:00` 🧠 web was OOM-killed (exit code 137) — '
                 'it ran out of memory. Consider raising its memory limit.\n'
                 '`2026-11-02 01:00:00` 🩺 db turned UNHEALTHY (health was: '
                 'healthy).\n'
                 '`2026-11-01 00:00:00` 💥 web exited with code 1.'],
         'raised': None},
    ('discord', 'multi', 'ev_three', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container events**\n'
                 '`<ts>` **oom** `web` (code=137)\n'
                 '`<ts>` **unhealthy** `db` (prev=healthy)\n'
                 '`<ts>` **exited** `web` (code=1)  []'],
         'raised': None},
    ('discord', 'one', 'ev_three', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container events**\n'
                 '`<ts>` **oom** `web` (code=137)\n'
                 '`<ts>` **unhealthy** `db` (prev=healthy)\n'
                 '`<ts>` **exited** `web` (code=1)  []'],
         'raised': None},
    ('web', 'multi', 'ev_three', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="table-scroll"><table>\n'
                 '<tr><th>Date</th><th>Name</th><th>Detail</th></tr>\n'
                 '<tr>\n'
                 '<td>2026-11-03 02:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">🧠 web was OOM-killed (exit code '
                 '137) — it ran out of memory. Consider raising its memory '
                 'limit.<div class="event-res"><div>Host memory (used/total): '
                 '92%</div><div>Top memory when it died: web 1.2 GB, db 300 '
                 'MB</div><div>Top CPU when it died: web 80%</div><div>⚠️ The '
                 'kernel OOM-killed it — this was memory.</div></div></td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-02 01:00:00</td>\n'
                 '<td>db</td>\n'
                 '<td style="font-size:12px">🩺 db turned UNHEALTHY (health '
                 'was: healthy).</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-01 00:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">💥 web exited with code 1.</td>\n'
                 '</tr>\n'
                 '</table></div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('web', 'one', 'ev_three', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="table-scroll"><table>\n'
                 '<tr><th>Date</th><th>Name</th><th>Detail</th></tr>\n'
                 '<tr>\n'
                 '<td>2026-11-03 02:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">🧠 web was OOM-killed (exit code '
                 '137) — it ran out of memory. Consider raising its memory '
                 'limit.<div class="event-res"><div>Host memory (used/total): '
                 '92%</div><div>Top memory when it died: web 1.2 GB, db 300 '
                 'MB</div><div>Top CPU when it died: web 80%</div><div>⚠️ The '
                 'kernel OOM-killed it — this was memory.</div></div></td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-02 01:00:00</td>\n'
                 '<td>db</td>\n'
                 '<td style="font-size:12px">🩺 db turned UNHEALTHY (health '
                 'was: healthy).</td>\n'
                 '</tr><tr>\n'
                 '<td>2026-11-01 00:00:00</td>\n'
                 '<td>web</td>\n'
                 '<td style="font-size:12px">💥 web exited with code 1.</td>\n'
                 '</tr>\n'
                 '</table></div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('telegram', 'multi', 'ev_corrupt', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 No container events recorded yet. Health flips, non-zero '
                 'exits, OOM kills and crash-restarts will show up here.'],
         'raised': None},
    ('telegram', 'single', 'ev_corrupt', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 No container events recorded yet. Health flips, non-zero '
                 'exits, OOM kills and crash-restarts will show up here.'],
         'raised': None},
    ('telegram', 'none', 'ev_corrupt', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 No container events recorded yet. Health flips, non-zero '
                 'exits, OOM kills and crash-restarts will show up here.'],
         'raised': None},
    ('discord', 'multi', 'ev_corrupt', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🩺 No container events recorded yet. Health flips, '
                 'non-zero exits, OOM kills and crash-restarts will show up '
                 'here.  []'],
         'raised': None},
    ('discord', 'one', 'ev_corrupt', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🩺 No container events recorded yet. Health flips, '
                 'non-zero exits, OOM kills and crash-restarts will show up '
                 'here.  []'],
         'raised': None},
    ('web', 'multi', 'ev_corrupt', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="empty">\n'
                 '  <div class="empty-icon">🩺</div>\n'
                 '  <div class="empty-title">No events recorded</div>\n'
                 '  <div class="empty-hint">Health flips, non-zero exits, OOM '
                 'kills and crash-restarts will show up here.</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('web', 'one', 'ev_corrupt', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="empty">\n'
                 '  <div class="empty-icon">🩺</div>\n'
                 '  <div class="empty-title">No events recorded</div>\n'
                 '  <div class="empty-hint">Health flips, non-zero exits, OOM '
                 'kills and crash-restarts will show up here.</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('telegram', 'multi', 'ev_dict', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': [],
         'raised': 'KeyError'},
    ('telegram', 'single', 'ev_dict', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': [],
         'raised': 'KeyError'},
    ('telegram', 'none', 'ev_dict', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': [],
         'raised': 'KeyError'},
    ('discord', 'multi', 'ev_dict', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🩺 No container events recorded yet. Health flips, '
                 'non-zero exits, OOM kills and crash-restarts will show up '
                 'here.  []'],
         'raised': None},
    ('discord', 'one', 'ev_dict', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🩺 No container events recorded yet. Health flips, '
                 'non-zero exits, OOM kills and crash-restarts will show up '
                 'here.  []'],
         'raised': None},
    ('web', 'multi', 'ev_dict', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="empty">\n'
                 '  <div class="empty-icon">🩺</div>\n'
                 '  <div class="empty-title">No events recorded</div>\n'
                 '  <div class="empty-hint">Health flips, non-zero exits, OOM '
                 'kills and crash-restarts will show up here.</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('web', 'one', 'ev_dict', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="empty">\n'
                 '  <div class="empty-icon">🩺</div>\n'
                 '  <div class="empty-title">No events recorded</div>\n'
                 '  <div class="empty-hint">Health flips, non-zero exits, OOM '
                 'kills and crash-restarts will show up here.</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('telegram', 'multi', 'ev_null', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 No container events recorded yet. Health flips, non-zero '
                 'exits, OOM kills and crash-restarts will show up here.'],
         'raised': None},
    ('telegram', 'single', 'ev_null', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 No container events recorded yet. Health flips, non-zero '
                 'exits, OOM kills and crash-restarts will show up here.'],
         'raised': None},
    ('telegram', 'none', 'ev_null', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 No container events recorded yet. Health flips, non-zero '
                 'exits, OOM kills and crash-restarts will show up here.'],
         'raised': None},
    ('discord', 'multi', 'ev_null', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🩺 No container events recorded yet. Health flips, '
                 'non-zero exits, OOM kills and crash-restarts will show up '
                 'here.  []'],
         'raised': None},
    ('discord', 'one', 'ev_null', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🩺 No container events recorded yet. Health flips, '
                 'non-zero exits, OOM kills and crash-restarts will show up '
                 'here.  []'],
         'raised': None},
    ('web', 'multi', 'ev_null', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="empty">\n'
                 '  <div class="empty-icon">🩺</div>\n'
                 '  <div class="empty-title">No events recorded</div>\n'
                 '  <div class="empty-hint">Health flips, non-zero exits, OOM '
                 'kills and crash-restarts will show up here.</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('web', 'one', 'ev_null', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="empty">\n'
                 '  <div class="empty-icon">🩺</div>\n'
                 '  <div class="empty-title">No events recorded</div>\n'
                 '  <div class="empty-hint">Health flips, non-zero exits, OOM '
                 'kills and crash-restarts will show up here.</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('telegram', 'multi', 'ev_empty_list', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 No container events recorded yet. Health flips, non-zero '
                 'exits, OOM kills and crash-restarts will show up here.'],
         'raised': None},
    ('telegram', 'single', 'ev_empty_list', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 No container events recorded yet. Health flips, non-zero '
                 'exits, OOM kills and crash-restarts will show up here.'],
         'raised': None},
    ('telegram', 'none', 'ev_empty_list', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 No container events recorded yet. Health flips, non-zero '
                 'exits, OOM kills and crash-restarts will show up here.'],
         'raised': None},
    ('discord', 'multi', 'ev_empty_list', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🩺 No container events recorded yet. Health flips, '
                 'non-zero exits, OOM kills and crash-restarts will show up '
                 'here.  []'],
         'raised': None},
    ('discord', 'one', 'ev_empty_list', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🩺 No container events recorded yet. Health flips, '
                 'non-zero exits, OOM kills and crash-restarts will show up '
                 'here.  []'],
         'raised': None},
    ('web', 'multi', 'ev_empty_list', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="empty">\n'
                 '  <div class="empty-icon">🩺</div>\n'
                 '  <div class="empty-title">No events recorded</div>\n'
                 '  <div class="empty-hint">Health flips, non-zero exits, OOM '
                 'kills and crash-restarts will show up here.</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('web', 'one', 'ev_empty_list', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="empty">\n'
                 '  <div class="empty-icon">🩺</div>\n'
                 '  <div class="empty-title">No events recorded</div>\n'
                 '  <div class="empty-hint">Health flips, non-zero exits, OOM '
                 'kills and crash-restarts will show up here.</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('telegram', 'multi', 'ev_string', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': [],
         'raised': 'AttributeError'},
    ('telegram', 'single', 'ev_string', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': [],
         'raised': 'AttributeError'},
    ('telegram', 'none', 'ev_string', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': [],
         'raised': 'AttributeError'},
    ('discord', 'multi', 'ev_string', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🩺 No container events recorded yet. Health flips, '
                 'non-zero exits, OOM kills and crash-restarts will show up '
                 'here.  []'],
         'raised': None},
    ('discord', 'one', 'ev_string', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🩺 No container events recorded yet. Health flips, '
                 'non-zero exits, OOM kills and crash-restarts will show up '
                 'here.  []'],
         'raised': None},
    ('web', 'multi', 'ev_string', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="empty">\n'
                 '  <div class="empty-icon">🩺</div>\n'
                 '  <div class="empty-title">No events recorded</div>\n'
                 '  <div class="empty-hint">Health flips, non-zero exits, OOM '
                 'kills and crash-restarts will show up here.</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('web', 'one', 'ev_string', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="empty">\n'
                 '  <div class="empty-icon">🩺</div>\n'
                 '  <div class="empty-title">No events recorded</div>\n'
                 '  <div class="empty-hint">Health flips, non-zero exits, OOM '
                 'kills and crash-restarts will show up here.</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('telegram', 'multi', 'ev_number', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': [],
         'raised': 'TypeError'},
    ('telegram', 'single', 'ev_number', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': [],
         'raised': 'TypeError'},
    ('telegram', 'none', 'ev_number', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': [],
         'raised': 'TypeError'},
    ('discord', 'multi', 'ev_number', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🩺 No container events recorded yet. Health flips, '
                 'non-zero exits, OOM kills and crash-restarts will show up '
                 'here.  []'],
         'raised': None},
    ('discord', 'one', 'ev_number', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🩺 No container events recorded yet. Health flips, '
                 'non-zero exits, OOM kills and crash-restarts will show up '
                 'here.  []'],
         'raised': None},
    ('web', 'multi', 'ev_number', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="empty">\n'
                 '  <div class="empty-icon">🩺</div>\n'
                 '  <div class="empty-title">No events recorded</div>\n'
                 '  <div class="empty-hint">Health flips, non-zero exits, OOM '
                 'kills and crash-restarts will show up here.</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('web', 'one', 'ev_number', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="empty">\n'
                 '  <div class="empty-icon">🩺</div>\n'
                 '  <div class="empty-title">No events recorded</div>\n'
                 '  <div class="empty-hint">Health flips, non-zero exits, OOM '
                 'kills and crash-restarts will show up here.</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('telegram', 'multi', 'ev_zero', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 No container events recorded yet. Health flips, non-zero '
                 'exits, OOM kills and crash-restarts will show up here.'],
         'raised': None},
    ('telegram', 'single', 'ev_zero', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 No container events recorded yet. Health flips, non-zero '
                 'exits, OOM kills and crash-restarts will show up here.'],
         'raised': None},
    ('telegram', 'none', 'ev_zero', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 No container events recorded yet. Health flips, non-zero '
                 'exits, OOM kills and crash-restarts will show up here.'],
         'raised': None},
    ('discord', 'multi', 'ev_zero', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🩺 No container events recorded yet. Health flips, '
                 'non-zero exits, OOM kills and crash-restarts will show up '
                 'here.  []'],
         'raised': None},
    ('discord', 'one', 'ev_zero', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🩺 No container events recorded yet. Health flips, '
                 'non-zero exits, OOM kills and crash-restarts will show up '
                 'here.  []'],
         'raised': None},
    ('web', 'multi', 'ev_zero', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="empty">\n'
                 '  <div class="empty-icon">🩺</div>\n'
                 '  <div class="empty-title">No events recorded</div>\n'
                 '  <div class="empty-hint">Health flips, non-zero exits, OOM '
                 'kills and crash-restarts will show up here.</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('web', 'one', 'ev_zero', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="empty">\n'
                 '  <div class="empty-icon">🩺</div>\n'
                 '  <div class="empty-title">No events recorded</div>\n'
                 '  <div class="empty-hint">Health flips, non-zero exits, OOM '
                 'kills and crash-restarts will show up here.</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('telegram', 'multi', 'ev_nondict', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': [],
         'raised': 'AttributeError'},
    ('telegram', 'single', 'ev_nondict', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': [],
         'raised': 'AttributeError'},
    ('telegram', 'none', 'ev_nondict', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': [],
         'raised': 'AttributeError'},
    ('discord', 'multi', 'ev_nondict', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container events**\n'
                 '`<ts>` **exited** `web` (code=1)  []'],
         'raised': None},
    ('discord', 'one', 'ev_nondict', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> **Container events**\n'
                 '`<ts>` **exited** `web` (code=1)  []'],
         'raised': None},
    ('web', 'multi', 'ev_nondict', 'GET /history'):
        {'card': '<no event card>',
         'escapes': [],
         'out': [],
         'raised': 'AttributeError',
         'status': ''},
    ('web', 'one', 'ev_nondict', 'GET /history'):
        {'card': '<no event card>',
         'escapes': [],
         'out': [],
         'raised': 'AttributeError',
         'status': ''},
    ('telegram', 'multi', 'ev_only_nondict', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': [],
         'raised': 'AttributeError'},
    ('telegram', 'single', 'ev_only_nondict', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': [],
         'raised': 'AttributeError'},
    ('telegram', 'none', 'ev_only_nondict', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': [],
         'raised': 'AttributeError'},
    ('discord', 'multi', 'ev_only_nondict', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🩺 No container events recorded yet. Health flips, '
                 'non-zero exits, OOM kills and crash-restarts will show up '
                 'here.  []'],
         'raised': None},
    ('discord', 'one', 'ev_only_nondict', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🩺 No container events recorded yet. Health flips, '
                 'non-zero exits, OOM kills and crash-restarts will show up '
                 'here.  []'],
         'raised': None},
    ('web', 'multi', 'ev_only_nondict', 'GET /history'):
        {'card': '<no event card>',
         'escapes': [],
         'out': [],
         'raised': 'AttributeError',
         'status': ''},
    ('web', 'one', 'ev_only_nondict', 'GET /history'):
        {'card': '<no event card>',
         'escapes': [],
         'out': [],
         'raised': 'AttributeError',
         'status': ''},
    ('telegram', 'multi', 'ev_badbyte', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 No container events recorded yet. Health flips, non-zero '
                 'exits, OOM kills and crash-restarts will show up here.'],
         'raised': None},
    ('telegram', 'single', 'ev_badbyte', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 No container events recorded yet. Health flips, non-zero '
                 'exits, OOM kills and crash-restarts will show up here.'],
         'raised': None},
    ('telegram', 'none', 'ev_badbyte', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['🩺 No container events recorded yet. Health flips, non-zero '
                 'exits, OOM kills and crash-restarts will show up here.'],
         'raised': None},
    ('discord', 'multi', 'ev_badbyte', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🩺 No container events recorded yet. Health flips, '
                 'non-zero exits, OOM kills and crash-restarts will show up '
                 'here.  []'],
         'raised': None},
    ('discord', 'one', 'ev_badbyte', '/events'):
        {'escapes': [],
         'events': [],
         'hosts': {},
         'out': ['<ack deferred ephemeral>',
                 '<edit> 🩺 No container events recorded yet. Health flips, '
                 'non-zero exits, OOM kills and crash-restarts will show up '
                 'here.  []'],
         'raised': None},
    ('web', 'multi', 'ev_badbyte', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="empty">\n'
                 '  <div class="empty-icon">🩺</div>\n'
                 '  <div class="empty-title">No events recorded</div>\n'
                 '  <div class="empty-hint">Health flips, non-zero exits, OOM '
                 'kills and crash-restarts will show up here.</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
    ('web', 'one', 'ev_badbyte', 'GET /history'):
        {'card': '<h2>Container Events</h2>\n'
                 '<div class="empty">\n'
                 '  <div class="empty-icon">🩺</div>\n'
                 '  <div class="empty-title">No events recorded</div>\n'
                 '  <div class="empty-hint">Health flips, non-zero exits, OOM '
                 'kills and crash-restarts will show up here.</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '</div>\n'
                 '<div class="footer">\n'
                 '<a '
                 'href="https://github.com/amayer1983/docksentry/releases/tag/v<VERSION>" '
                 'target="_blank" rel="noopener noreferrer">Docksentry '
                 'v<VERSION></a>\n'
                 ' · <a href="https://github.com/amayer1983/docksentry" '
                 'target="_blank" rel="noopener noreferrer">GitHub</a>\n'
                 ' · <a '
                 'href="https://github.com/amayer1983/docksentry/releases" '
                 'target="_blank" rel="noopener noreferrer">Releases</a>\n'
                 ' · <a href="https://github.com/sponsors/amayer1983" '
                 'target="_blank" rel="noopener noreferrer">❤ Sponsor</a>\n'
                 '</div>\n'
                 '<script src="/static/app.js?v=<VERSION>"></script>\n'
                 '</body>\n'
                 '</html>',
         'escapes': [],
         'out': [],
         'raised': None,
         'status': '200'},
}
# ── end of the generated table ──


def golden_checks():
    checks = {}
    got = _run_all()
    for key, rec in got.items():
        want = GOLDEN.get(key)
        checks[f"golden {' · '.join(key)}"] = (
            want == rec, f"got {rec!r}" if want != rec else "")
    for key in GOLDEN:
        if key not in got:
            checks[f"golden {' · '.join(key)} still has a row"] = (
                False, "row vanished")
    return checks


# ── the core itself ────────────────────────────────────────────────────
class _Store:
    def __init__(self, groups):
        self.groups = groups

    def get_groups(self):
        return self.groups


class _Host:
    def __init__(self, name, endpoint, is_local=False):
        self.name, self.endpoint, self.is_local = name, endpoint, is_local
        self.backend = None


class _Registry(list):
    def __init__(self, hosts, multi):
        super().__init__(hosts)
        self.is_multi = multi
        self.names = [h.name for h in hosts]


def _core():
    try:
        import readouts
    except ImportError:
        return None
    return readouts


class _Raised:
    def __init__(self, e):
        self.name = type(e).__name__

    def __repr__(self):
        return f"<raised {self.name}>"


def _try(fn, *a):
    """`fn(*a)`, or what it raised — a check that is red, not a crash."""
    try:
        return fn(*a)
    except Exception as e:                              # noqa: BLE001
        return _Raised(e)


def core_checks():
    """The core's data for the states above, checked against values
    written out by hand — not against what the channels make of them."""
    import tempfile
    from i18n import get_translator
    checks = {}
    r = _core()
    checks["the core module app/readouts.py exists"] = (
        r is not None, "import readouts failed")
    if r is None:
        return checks
    tmp = tempfile.mkdtemp()
    try:
        want = {"full": _EVENTS, "ev_three": _EVENTS[:3], "ev_corrupt": [],
                "ev_dict": {"a": 1}, "ev_null": [], "ev_empty_list": [],
                "ev_string": "abc", "ev_number": 5, "ev_zero": [],
                "ev_nondict": [_EVENTS[0], 7, "x"],
                "ev_only_nondict": [7, None], "ev_badbyte": []}
        for state, raw in EVENT_FILES.items():
            path = os.path.join(tmp, state + ".json")
            with open(path, "wb") as f:
                f.write(raw)
            got = _try(r.read_events, path)
            checks[f"read_events: {state} reads as stored"] = (
                got == want[state], f"got {got!r}"[:300])
        # Named by what they are, not by the temp path: that changed the
        # check's name, and VERIFICATION.md, at every run.
        for label, path in (("None", None), ("''", ""),
                            ("a file that is not there",
                             os.path.join(tmp, "missing.json")),
                            ("a directory", tmp)):
            got = _try(r.read_events, path)
            checks[f"read_events: {label} is no events"] = (
                got == [], f"got {got!r}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    evs = [{"n": i} for i in range(20)]
    got = r.latest(evs, 15)
    checks["latest: the last 15, newest first"] = (
        [e["n"] for e in got] == list(range(19, 4, -1)), f"got {got!r}")
    checks["latest: fewer than the limit, all of them"] = (
        r.latest(evs[:2], 15) == [{"n": 1}, {"n": 0}], "")
    checks["entries: only the objects"] = (
        r.entries([{"a": 1}, 7, "x", None, [], {"b": 2}])
        == [{"a": 1}, {"b": 2}], "")
    t = get_translator("en")
    for ev, text in (
            ({"kind": "exited", "container": "web", "detail": {"code": 1}},
             "💥 web exited with code 1."),
            ({"kind": "weird", "container": "web"}, "monitor_weird"),
            ({"kind": "exited", "container": "db", "detail": ["x"]},
             "exited: db"),
            ({"container": "db"}, "monitor_"),
            ({"kind": "exited", "detail": {"code": 2}},
             "💥 ? exited with code 2.")):
        got = _try(r.event_text, t, ev)
        checks[f"event_text: {ev!r}"] = (got == text, f"got {got!r}")
    for ev, lines in (
            ({}, []),
            ({"resources": {}}, []),
            ({"container": "web", "resources": {
                "host": "92%", "load": "1.5", "victim": "512 MB",
                "mem": "m", "cpu": "c", "cpu_quiet": "3", "oom_flag": "yes"}},
             [("monitor_host_memory", {"state": "92%"}),
              ("monitor_host_cpu", {"state": "1.5"}),
              ("monitor_victim_usage", {"state": "512 MB", "name": "web"}),
              ("monitor_top_memory", {"list": "m"}),
              ("monitor_top_cpu", {"list": "c"}),
              ("monitor_oom_flag_yes", {})]),
            ({"resources": {"at": "after", "mem": "m", "cpu_quiet": "3"}},
             [("monitor_top_memory_after", {"list": "m"}),
              ("monitor_top_cpu_quiet_after", {"pct": "3"})]),
            ({"resources": {"at": "death", "victim": "1 GB"}},
             [("monitor_victim_usage", {"state": "1 GB", "name": "?"})])):
        got = _try(r.resource_lines, ev)
        checks[f"resource_lines: {ev!r}"[:120]] = (
            got == lines, f"got {got!r}")
    # groups
    store = _Store({"media": {"name": "Media VPN",
                              "containers": ["gluetun", "sonarr", "radarr"],
                              "restart_dependents": True},
                    "solo": {"name": "Solo", "containers": ["pihole"]},
                    "noname": {"containers": []},
                    "vpn2": {"name": "Other VPN", "containers": ["x"]}})
    rows = r.group_rows(store)
    checks["group_rows: every group in stored order, as data"] = (
        [(g.gid, g.name, g.members, g.restart_dependents, g.head,
          g.followers) for g in rows] == [
            ("media", "Media VPN", ("gluetun", "sonarr", "radarr"), True,
             "gluetun", ("sonarr", "radarr")),
            ("solo", "Solo", ("pihole",), False, None, ()),
            ("noname", "noname", (), False, None, ()),
            ("vpn2", "Other VPN", ("x",), False, None, ())],
        f"got {rows!r}")
    checks["group_rows: no groups, no rows"] = (
        r.group_rows(_Store({})) == [] and r.group_rows(_Store(None)) == [],
        "")
    for arg, gid in (("media", "media"), ("MEDIA", "media"),
                     ("media vpn", "media"), ("sol", "solo"),
                     ("vpn", None), ("nope", None), (" Solo ", "solo")):
        got = r.resolve_group(store, arg)[0]
        checks[f"resolve_group: {arg!r} → {gid!r}"] = (
            got == gid, f"got {got!r}")
    checks["resolve_group: no groups at all"] = (
        r.resolve_group(_Store({}), "x") == (None, None), "")
    local, nas = _Host("local", "", True), _Host("nas", "ssh://nas")
    checks["is_remote: none and the local host are local, nas is not"] = (
        (r.is_remote(None), r.is_remote(local), r.is_remote(nas))
        == (False, False, True), "")
    g = store.groups["media"]
    d = r.group_detail("media", g, {"gluetun", "radarr"}, remote=False)
    checks["group_detail: who is up, the head, the button on a local group"] = (
        (d.gid, d.name, d.restart_dependents, d.offer_restart,
         [(x.name, x.running, x.head) for x in d.members]) == (
            "media", "Media VPN", True, True,
            [("gluetun", True, True), ("sonarr", False, False),
             ("radarr", True, False)]), f"got {d!r}")
    checks["group_detail: no button on a remote group"] = (
        r.group_detail("media", g, set(), remote=True).offer_restart is False,
        "")
    checks["group_detail: no button on a group of one"] = (
        r.group_detail("solo", {"name": "Solo", "containers": ["p"],
                                "restart_dependents": True}, set(),
                       remote=False).offer_restart is False, "")
    checks["group_detail: no button without restart-dependents"] = (
        r.group_detail("x", {"containers": ["a", "b"]}, set(),
                       remote=False).offer_restart is False, "")
    # settings
    import types
    cfg = types.SimpleNamespace(cron_schedule="0 4 * * *", language="de",
                                auto_selfupdate=1, debug=0,
                                exclude_containers=["a", "b"])
    multi = _Registry([local, nas], True)
    v = r.settings_view(cfg, ["p1", "p2"], ["u1"], multi)
    checks["settings_view: the configured values and the lists as handed in"] = (
        (v.schedule, v.language, v.auto_selfupdate, v.debug, v.exclude,
         v.pinned, v.autoupdate, v.hosts) == (
            "0 4 * * *", "de", True, False, ("a", "b"), ("p1", "p2"),
            ("u1",), ("local", "nas")), f"got {v!r}")
    v = r.settings_view(types.SimpleNamespace(), None, None,
                        _Registry([local], False))
    checks["settings_view: one host names none; unset reads as '?' / off"] = (
        (v.schedule, v.language, v.auto_selfupdate, v.debug, v.exclude,
         v.pinned, v.autoupdate, v.hosts) == (
            "?", "?", False, False, (), (), (), ()), f"got {v!r}")
    checks["maintenance_on: unreadable is off"] = (
        r.maintenance_on(types.SimpleNamespace()) is False, "")
    # hosts
    checks["host_rows: one host is no list"] = (
        r.host_rows(None) is None
        and r.host_rows(_Registry([local], False)) is None, "")
    rows = r.host_rows(multi)
    checks["host_rows: name and where, in registry order"] = (
        [(h.name, h.where, h.is_local) for h in (rows or [])] == [
            ("local", "local", True), ("nas", "ssh://nas", False)],
        f"got {rows!r}")
    for typed, ep in (("nas", "ssh://nas"), ("NAS", "ssh://nas"),
                      ("local", "local"), ("ssh://y", "ssh://y"),
                      ("nasx", "nasx")):
        got = r.hostcheck_target(multi, typed)
        checks[f"hostcheck_target: {typed!r} → {ep!r}"] = (
            got == ep, f"got {got!r}")
    checks["hostcheck_target: no registry, as typed"] = (
        r.hostcheck_target(None, "nas") == "nas", "")
    return checks


#: (file, owner or None, method, what the method must call, what it must
#: no longer do itself). `None` as owner: a stretch of module source,
#: cut from the first to the second marker.
_NO_PRIVATE_COPY = (
    ("telegram_bot", "TelegramBot", "_build_events_msg",
     "readouts.read_events(", ("json.load", "open(")),
    ("telegram_bot", "TelegramBot", "_build_events_msg",
     "readouts.event_text(", ("monitor_{kind}",)),
    ("telegram_bot", "TelegramBot", "_resolve_group",
     "readouts.resolve_group(", ("get_groups",)),
    ("telegram_bot", "TelegramBot", "_build_groups_list",
     "readouts.group_rows(", ("get_groups",)),
    ("telegram_bot", "TelegramBot", "_build_group_detail",
     "readouts.group_detail(", ("is_local", "get(\"containers")),
    ("telegram_bot", "TelegramBot", "_cmd_hosts",
     "readouts.host_rows(", ("h.endpoint", "_h.endpoint", "is_multi")),
    ("telegram_bot", "TelegramBot", "_cmd_hosts",
     "readouts.hostcheck_target(", ("for _h in",)),
    ("telegram_bot", "TelegramBot", "_cmd_settings",
     "readouts.settings_view(", ("self.config.",)),
    ("discord_bot", "DiscordBot", "_cmd_events",
     "readouts.read_events(", ("json.load", "open(")),
    ("discord_bot", "DiscordBot", "_cmd_groups",
     "readouts.group_rows(", ("get_groups",)),
    ("discord_bot", "DiscordBot", "_cmd_hosts",
     "readouts.host_rows(", ("h.endpoint", "is_multi")),
    ("discord_bot", "DiscordBot", "_cmd_settings",
     "readouts.settings_view(", ("getattr(cfg", "get_state")),
    ("web_ui", None, ("# ── Monitor events (v1.48.1)",
                      'content += f"""<div class="card">\n<h2>{t("web_events")}'),
     "readouts.read_events(", ("json.load", "open(", "monitor_{kind}",
                               "monitor_top_cpu")),
)


def copy_checks():
    """No channel keeps a reader or a decision of its own next to the
    core's."""
    import importlib
    import srcslice
    checks = {}
    for mod, owner, what, needs, gone in _NO_PRIVATE_COPY:
        module = importlib.import_module(mod)
        if owner is None:
            with open(module.__file__, encoding="utf-8") as f:
                whole = f.read()
            src = srcslice.section(whole, what[0], what[1],
                                   label=f"{mod} events card")
            label = f"{mod}: the event card"
        else:
            src = srcslice.method_source(getattr(module, owner), what,
                                         label=f"{owner}.{what}")
            label = f"{owner}.{what}"
        checks[f"{label} asks the core ({needs.rstrip('(')})"] = (
            src is not None and needs in src, "")
        for g in gone:
            checks[f"{label} has no {g!r} of its own"] = (
                src is not None and g not in src, "")
    # The event log has one reader; the monitor, which writes it, is the
    # only other module that opens it.
    app = os.path.dirname(os.path.abspath(sys.modules["readouts"].__file__)) \
        if _core() is not None else m.APP
    for name in sorted(os.listdir(app)):
        if not name.endswith(".py") or name in ("readouts.py", "monitor.py",
                                                 "config.py"):
            continue
        with open(os.path.join(app, name), encoding="utf-8") as f:
            text = f.read()
        lines = text.splitlines()
        # The path may stand on the line after the reader's name.
        bad = [ln.strip() for i, ln in enumerate(lines)
               if "monitor_events_file" in ln
               and not ln.strip().startswith("#")
               and "readouts.read_events(" not in ln
               and not (i and lines[i - 1].rstrip().endswith(
                   "readouts.read_events("))]
        checks[f"{name}: reads the event log only through the core"] = (
            not bad, f"{bad!r}")
    return checks


def main():
    if "--snapshot" in sys.argv:
        snapshot()
        return 0
    checks = golden_checks()
    for part in (core_checks, copy_checks):
        try:
            checks.update(part())
        except Exception as e:                          # noqa: BLE001
            checks[f"{part.__name__} ran to the end"] = (
                False, f"raised {type(e).__name__}: {e}")
    bad = 0
    for name, (ok, why) in checks.items():
        print(("  ✅ " if ok else "  ❌ ") + name
              + ("" if ok else f"\n      {why[:1500]}"))
        bad += not ok
    print(f"\n{len(checks) - bad} passed, {bad} failed")
    print("PASS" if not bad else "FAIL")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
