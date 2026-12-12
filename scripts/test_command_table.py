#!/usr/bin/env python3
"""One declaration per command; Telegram's and Discord's lists are views of it.

Until D1 every command was written down twice: once as a tuple in
`telegram_bot._BOT_COMMANDS` (picker text, /help keys) and once as a
dict in `discord_bot.COMMANDS` (slash-command schema). The two lists
agreed because a test compared their name sets, not because anything
made them agree. `app/commands.py` holds one `Command` per command now,
and both lists are derived from it.

What this holds:

  * the two views are exactly what the two literal lists were on the
    tree before D1 (frozen copies below, generated from 421b326 with
    `ast.literal_eval` and `pprint(sort_dicts=False)`, not retyped) —
    same entries, same order, same dict key order — apart from the
    changes made on purpose since, each marked where it sits (D14:
    /audit's `host` option);
  * the payloads that leave the process are byte-identical: the Discord
    registration (`_harden_commands(COMMANDS)` as JSON) and the Telegram
    `setMyCommands` call, driven through the real method — pinned by
    their SHA-256 measured on 421b326 (Discord's re-measured after D14);
  * the views are computed from `commands.COMMANDS` (swap the table and
    both views follow), and marking autocomplete on Discord's copy does
    not write back into the declaration;
  * every help_key / detail_key is a key in en.json and in every other
    language file;
  * the targeting mode and confirm flag of each command, read off
    today's dispatchers (see the table below and app/commands.py).

`--app DIR` runs it against another tree's app/ (that is how it was
seen red before app/commands.py existed).
"""
import copy
import hashlib
import json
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

checks = {}

# ── frozen copies of the two literal lists as they stood on 421b326 ──
FROZEN_TELEGRAM = [('status',
  'Container overview (add a name for details + action buttons)',
  'help_status',
  'help_detail_status'),
 ('check',
  'Check for updates (add a name/glob to scope)',
  'help_check',
  'help_detail_check'),
 ('update',
  'Update a container or glob — /update <name|*>',
  'help_update',
  'help_detail_update'),
 ('updates', 'Show pending updates', 'help_updates', 'help_detail_updates'),
 ('cleanup', 'Remove unused images', 'help_cleanup', 'help_detail_cleanup'),
 ('checkimages',
  'How much space /cleanup would free (dry-run)',
  'help_checkimages',
  'help_detail_checkimages'),
 ('start',
  'Start a stopped container — /start <name>',
  'help_lifecycle',
  'help_detail_lifecycle'),
 ('stop',
  'Stop a running container — /stop <name>',
  'help_lifecycle',
  'help_detail_lifecycle'),
 ('restart',
  'Restart a container — /restart <name>, or Docksentry itself with no name',
  'help_lifecycle',
  'help_detail_lifecycle'),
 ('maintenance',
  'Pause auto-updates — /maintenance 2h or /maintenance off',
  'help_maintenance',
  'help_detail_maintenance'),
 ('history', 'Recent update history', 'help_history', 'help_detail_history'),
 ('events',
  'Recent container events (crashes, OOM, health flips)',
  'help_events',
  'help_detail_events'),
 ('groups',
  'Show container groups — /groups or /groups <name>',
  'help_groups',
  'help_detail_groups'),
 ('pin',
  'Skip updates for a container — /pin <name>',
  'help_pin',
  'help_detail_pin'),
 ('unpin',
  'Re-enable updates — /unpin <name>',
  'help_unpin',
  'help_detail_pin'),
 ('autoupdate',
  'Toggle auto-update — /autoupdate <name>',
  'help_autoupdate',
  'help_detail_autoupdate'),
 ('cooldown',
  'Per-container update cooldown — /cooldown <name> <seconds>',
  'help_cooldown',
  'help_detail_cooldown'),
 ('protect',
  'Protect a container from Stop — /protect <name>',
  'help_protect',
  'help_detail_protect'),
 ('setlink',
  'Set repo/changelog link — /setlink <name> <url>',
  'help_setlink',
  'help_detail_setlink'),
 ('audit',
  'Audit a container, or Docksentry itself when you name none',
  'help_audit',
  'help_detail_audit'),
 ('backup',
  'Send a backup of settings, groups and pins as a file',
  'help_backup',
  'help_detail_backup'),
 ('restore',
  'Restore from a backup — send the file, or attach it here',
  'help_restore',
  'help_detail_restore'),
 ('note',
  'Attach a note to a container — /note <name> <text>',
  'help_note',
  'help_detail_note'),
 ('trustrunning',
  'Accept running-but-unhealthy for a container',
  'help_trustrunning',
  'help_detail_trustrunning'),
 ('askmajor',
  'Ask before applying a major update — /askmajor <name>',
  'help_askmajor',
  'help_detail_askmajor'),
 ('testchannel',
  'Send a test notification to every channel',
  'help_testchannel',
  'help_detail_testchannel'),
 ('hosts',
  'Show the hosts this instance manages',
  'help_hosts',
  'help_detail_hosts'),
 ('updateall',
  'Update every container with a pending update',
  'help_updateall',
  'help_detail_updateall'),
 ('selfupdate',
  'Update the bot itself (add a version to pin)',
  'help_selfupdate',
  'help_detail_selfupdate'),
 ('changelog',
  "What's new in versions ahead of yours",
  'help_changelog',
  'help_detail_changelog'),
 ('debug', 'Toggle debug mode', 'help_debug', 'help_detail_debug'),
 ('logs', 'Last 30 log lines — /logs <name>', 'help_logs', 'help_detail_logs'),
 ('lang',
  'Switch bot language — /lang en or /lang de',
  'help_lang',
  'help_detail_lang'),
 ('settings',
  'Show current settings',
  'help_settings',
  'help_detail_settings'),
 ('help',
  'Show all commands (or /help <cmd> for details)',
  'help_help',
  'help_detail_help')]

FROZEN_DISCORD = [{'name': 'status',
  'description': 'Show container status',
  'type': 1,
  'options': [{'name': 'container',
               'description': 'Limit to one container',
               'type': 3,
               'required': False},
              {'name': 'host',
               'description': 'Limit to one host',
               'type': 3,
               'required': False}]},
 {'name': 'backup',
  'description': 'Send a backup of settings, groups and pins as a file',
  'type': 1},
 {'name': 'help', 'description': 'What every command does', 'type': 1},
 {'name': 'note',
  'description': 'Attach a note to a container',
  'type': 1,
  'options': [{'name': 'container',
               'description': 'Container name',
               'type': 3,
               'required': True},
              {'name': 'text',
               'description': 'The note (omit to clear)',
               'type': 3,
               'required': False},
              {'name': 'host',
               'description': 'Host to act on (default: local)',
               'type': 3,
               'required': False}]},
 {'name': 'trustrunning',
  'description': 'Accept running-but-unhealthy for a container',
  'type': 1,
  'options': [{'name': 'container',
               'description': 'Container name',
               'type': 3,
               'required': False},
              {'name': 'host',
               'description': 'Host to act on (default: local)',
               'type': 3,
               'required': False}]},
 {'name': 'askmajor',
  'description': 'Ask before applying a major update',
  'type': 1,
  'options': [{'name': 'container',
               'description': 'Container name',
               'type': 3,
               'required': False},
              {'name': 'host',
               'description': 'Host to act on (default: local)',
               'type': 3,
               'required': False}]},
 {'name': 'testchannel',
  'description': 'Send a test notification to every channel',
  'type': 1},
 {'name': 'changelog',
  'description': 'What is new in versions ahead of yours',
  'type': 1},
 {'name': 'selfupdate',
  'description': 'Update Docksentry itself',
  'type': 1,
  'options': [{'name': 'version',
               'description': 'A version to pin, or `previous` (default: '
                              'latest)',
               'type': 3,
               'required': False}]},
 {'name': 'debug', 'description': 'Toggle debug logging', 'type': 1},
 {'name': 'lang',
  'description': 'Switch the language Docksentry answers in',
  'type': 1,
  'options': [{'name': 'code',
               'description': 'e.g. en, de',
               'type': 3,
               'required': True}]},
 {'name': 'setlink',
  'description': 'Set the changelog / repo link for a container',
  'type': 1,
  'options': [{'name': 'container',
               'description': 'Container name',
               'type': 3,
               'required': True},
              {'name': 'url',
               'description': 'Link (omit to clear)',
               'type': 3,
               'required': False},
              {'name': 'host',
               'description': 'Host to act on (default: local)',
               'type': 3,
               'required': False}]},
 {'name': 'audit',
  'description': 'Audit a container, or Docksentry itself when you name none',
  'type': 1,
  'options': [{'name': 'container',
               'description': 'Container to audit — leave empty to audit '
                              'Docksentry',
               'type': 3,
               'required': False},
              # D14: the one entry changed since 421b326. /audit had no
              # host option, so Discord looked on every host for the name.
              {'name': 'host',
               'description': 'Limit to one host',
               'type': 3,
               'required': False}]},
 {'name': 'restore',
  'description': 'Restore settings, groups and pins from a backup file',
  'type': 1,
  'options': [{'name': 'file',
               'description': 'A Docksentry backup (.json)',
               'type': 11,
               'required': True}]},
 {'name': 'check',
  'description': 'Check for container updates now',
  'type': 1,
  'options': [{'name': 'host',
               'description': 'Limit to one host',
               'type': 3,
               'required': False}]},
 {'name': 'updates', 'description': 'List pending updates', 'type': 1},
 {'name': 'hosts',
  'description': 'List the hosts this instance manages',
  'type': 1,
  'options': [{'name': 'check',
               'description': 'Try an endpoint before adding it, e.g. '
                              'ssh://user@10.0.0.5',
               'type': 3,
               'required': False}]},
 {'name': 'pin',
  'description': 'Pin a container so it is never updated',
  'type': 1,
  'options': [{'name': 'container',
               'description': 'Container to pin',
               'type': 3,
               'required': False},
              {'name': 'host',
               'description': 'Host to act on (default: local)',
               'type': 3,
               'required': False}]},
 {'name': 'unpin',
  'description': "Remove a container's update pin",
  'type': 1,
  'options': [{'name': 'container',
               'description': 'Container to unpin',
               'type': 3,
               'required': True},
              {'name': 'host',
               'description': 'Host to act on (default: local)',
               'type': 3,
               'required': False}]},
 {'name': 'autoupdate',
  'description': 'Toggle auto-update for a container',
  'type': 1,
  'options': [{'name': 'container',
               'description': 'Container to toggle',
               'type': 3,
               'required': False},
              {'name': 'host',
               'description': 'Host to act on (default: local)',
               'type': 3,
               'required': False}]},
 {'name': 'protect',
  'description': 'Toggle stop-protection for a container',
  'type': 1,
  'options': [{'name': 'container',
               'description': 'Container to toggle',
               'type': 3,
               'required': False},
              {'name': 'host',
               'description': 'Host to act on (default: local)',
               'type': 3,
               'required': False}]},
 {'name': 'cooldown',
  'description': 'Show, set or list per-container update cooldowns',
  'type': 1,
  'options': [{'name': 'container',
               'description': 'Container to configure',
               'type': 3,
               'required': False},
              {'name': 'seconds',
               'description': 'Cooldown seconds (0 clears it)',
               'type': 4,
               'required': False},
              {'name': 'host',
               'description': 'Host to act on (default: local)',
               'type': 3,
               'required': False}]},
 {'name': 'maintenance',
  'description': 'Show or set maintenance mode (e.g. 2h, 30m, forever, off)',
  'type': 1,
  'options': [{'name': 'duration',
               'description': '2h, 30m, 1d, forever or off — omit to just '
                              'show',
               'type': 3,
               'required': False}]},
 {'name': 'history',
  'description': 'Recent update history',
  'type': 1,
  'options': [{'name': 'container',
               'description': 'Limit to one container',
               'type': 3,
               'required': False}]},
 {'name': 'events',
  'description': 'Recent container events (crash, OOM, health flips)',
  'type': 1},
 {'name': 'logs',
  'description': "Tail a container's logs",
  'type': 1,
  'options': [{'name': 'container',
               'description': 'Container to read logs from',
               'type': 3,
               'required': True},
              {'name': 'lines',
               'description': 'How many lines to tail (default 30)',
               'type': 4,
               'required': False},
              {'name': 'host',
               'description': 'Limit to one host',
               'type': 3,
               'required': False}]},
 {'name': 'groups',
  'description': 'List the configured container groups',
  'type': 1},
 {'name': 'settings', 'description': 'Show the effective settings', 'type': 1},
 {'name': 'update',
  'description': 'Update one container that has a pending update',
  'type': 1,
  'options': [{'name': 'container',
               'description': 'Container to update',
               'type': 3,
               'required': True},
              {'name': 'host',
               'description': 'Host to act on (default: local)',
               'type': 3,
               'required': False}]},
 {'name': 'updateall',
  'description': 'Update every container with a pending update (asks first)',
  'type': 1,
  'options': [{'name': 'host',
               'description': 'Host to act on (default: local)',
               'type': 3,
               'required': False}]},
 {'name': 'restart',
  'description': 'Restart a container — or Docksentry itself, with no '
                 'container',
  'type': 1,
  'options': [{'name': 'container',
               'description': 'Container to restart (none, and no host: '
                              'restarts Docksentry)',
               'type': 3,
               'required': False},
              {'name': 'host',
               'description': 'Host to act on (default: local)',
               'type': 3,
               'required': False}]},
 {'name': 'stop',
  'description': 'Stop a container (asks first)',
  'type': 1,
  'options': [{'name': 'container',
               'description': 'Container to stop',
               'type': 3,
               'required': True},
              {'name': 'host',
               'description': 'Host to act on (default: local)',
               'type': 3,
               'required': False}]},
 {'name': 'start',
  'description': 'Start a stopped container',
  'type': 1,
  'options': [{'name': 'container',
               'description': 'Container to start',
               'type': 3,
               'required': True},
              {'name': 'host',
               'description': 'Host to act on (default: local)',
               'type': 3,
               'required': False}]},
 {'name': 'cleanup',
  'description': 'Remove unused images and build cache',
  'type': 1,
  'options': [{'name': 'host',
               'description': 'Host to clean (default: all)',
               'type': 3,
               'required': False}]},
 {'name': 'checkimages',
  'description': 'How much space /cleanup would free (dry-run)',
  'type': 1,
  'options': [{'name': 'host',
               'description': 'Limit to one host',
               'type': 3,
               'required': False}]}]

#: SHA-256 of `json.dumps(discord_bot._harden_commands(discord_bot.COMMANDS))`
#: (10607 bytes) and of the `commands` parameter Telegram's
#: `_register_commands_with_telegram` hands to setMyCommands (3086 bytes),
#: both measured on 421b326. Discord's again after D14 added /audit's
#: `host` option (10713 bytes then; 10726 now, the new /restart
#: description changed the payload and with it the SHA); Telegram's is
#: untouched by it.
DISCORD_PAYLOAD_SHA = (
    "d578971eee11c1be89479d64f8cf267c47481b513ba0cb9443bbe545d014a88d")
TELEGRAM_PAYLOAD_SHA = (
    "a53d0b5ebdca56bb863165a998f0a035728b583a0dacea0006d314a747706848")

#: Targeting per command, read off the dispatchers by hand before D12
#: (Telegram's `_resolve_targets`/`_state_targets`/`_flag_targets` call
#: per branch, Discord's `_hosts_for`/`_write_hosts_for` per `_cmd_*`).
#: Telegram's dispatcher reads it since D12, Discord's since D13. Written out
#: here rather than derived, so a changed declaration has to change this
#: table too.
EXPECTED_TARGETING = {
    "status": "read", "check": "read", "updates": "read",
    "checkimages": "read", "groups": "read", "logs": "read",
    "update": "write", "updateall": "write",
    "start": "write", "stop": "write", "restart": "write",
    "pin": "list_read_else_write", "autoupdate": "list_read_else_write",
    "protect": "list_read_else_write", "trustrunning": "list_read_else_write",
    "askmajor": "list_read_else_write", "cooldown": "list_read_else_write",
    "unpin": "write_strict", "note": "write_strict",
    "setlink": "write_strict",
    "cleanup": "all_default",
    "audit": "read",
    "maintenance": "none", "history": "none", "events": "none",
    "backup": "none", "restore": "none", "testchannel": "none",
    "hosts": "none", "selfupdate": "none", "changelog": "none",
    "debug": "none", "lang": "none", "settings": "none", "help": "none",
}
#: Asks before acting on every channel. /stop: both hand back a button
#: first (test_stop_confirms). /restore: the file is what does the work,
#: and both channels answer it with an offer and a button, Telegram's
#: restore_go:<token> and Discord's _new_confirmation("restore")
#: (test_restore_parity). Discord's /updateall asks too, Telegram's
#: does not, so it is not in here.
EXPECTED_CONFIRM = {"stop", "restore"}


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ── the declaration itself ──────────────────────────────────────────
try:
    import commands
except Exception as e:                                  # noqa: BLE001
    commands = None
    print(f"  → app/commands.py does not import: {type(e).__name__}: {e}")
checks["app/commands.py declares the command table"] = (
    commands is not None and hasattr(commands, "COMMANDS"))

table = list(getattr(commands, "COMMANDS", None) or [])
names = [c.name for c in table]
checks["…35 commands, each declared once"] = (
    len(table) == 35 and len(set(names)) == 35)

tg_view = dc_view = None
if commands is not None and hasattr(commands, "telegram_view"):
    tg_view = commands.telegram_view()
if commands is not None and hasattr(commands, "discord_view"):
    dc_view = commands.discord_view()

checks["the Telegram view is the old _BOT_COMMANDS, entry for entry"] = (
    tg_view == FROZEN_TELEGRAM
    and all(type(t) is tuple for t in (tg_view or [])))
checks["the Discord view is the old COMMANDS, entry for entry"] = (
    dc_view == FROZEN_DISCORD)
# == on dicts ignores key order; the registration is JSON, which does not.
checks["…with the same key order in every dict"] = (
    dc_view is not None
    and json.dumps(dc_view) == json.dumps(FROZEN_DISCORD))
if tg_view is not None and tg_view != FROZEN_TELEGRAM:
    for a, b in zip(tg_view, FROZEN_TELEGRAM):
        if a != b:
            print(f"  → Telegram: {a!r} != {b!r}")
if dc_view is not None and dc_view != FROZEN_DISCORD:
    for a, b in zip(dc_view, FROZEN_DISCORD):
        if a != b:
            print(f"  → Discord: {a.get('name')} differs")

checks["DISCORD_ORDER names every command exactly once"] = (
    commands is not None
    and sorted(getattr(commands, "DISCORD_ORDER", ())) == sorted(names))

# ── the two front ends use the views ────────────────────────────────
import discord_bot      # noqa: E402
import telegram_bot     # noqa: E402

checks["telegram_bot._BOT_COMMANDS is the Telegram view"] = (
    telegram_bot._BOT_COMMANDS == FROZEN_TELEGRAM)
checks["the Discord registration payload is byte-identical"] = (
    _sha(json.dumps(discord_bot._harden_commands(discord_bot.COMMANDS)))
    == DISCORD_PAYLOAD_SHA)

# The real registration method, with only the HTTP call replaced.
_sent = []
_bot = telegram_bot.TelegramBot.__new__(telegram_bot.TelegramBot)
_bot.config = types.SimpleNamespace(bot_token="1:x", chat_id="-100")
_bot.api_call = lambda method, params=None, **kw: (
    _sent.append((method, params)) or {"ok": True})
try:
    import contextlib
    import io
    with contextlib.redirect_stdout(io.StringIO()):
        _bot._register_commands_with_telegram()
except Exception as e:                                  # noqa: BLE001
    print(f"  → _register_commands_with_telegram raised {e!r}")
_payload = (_sent[0][1] or {}).get("commands") if _sent else None
checks["the Telegram setMyCommands payload is byte-identical"] = (
    len(_sent) == 1 and _sent[0][0] == "setMyCommands"
    and isinstance(_payload, str) and _sha(_payload) == TELEGRAM_PAYLOAD_SHA)

# Marking autocomplete mutates discord_bot.COMMANDS in place at import
# time. The declaration must not see that, or the next view (and D14's
# new option) would inherit flags nobody declared.
checks["Discord's autocomplete marks stay on Discord's copy"] = (
    commands is not None and hasattr(commands, "discord_view")
    and not any("autocomplete" in o
                for c in commands.discord_view()
                for o in c.get("options", [])))
# 37 since D14 (/audit's `host`).
checks["…while Discord's copy carries them (37 options)"] = (
    sum(1 for c in discord_bot.COMMANDS for o in c.get("options", [])
        if o.get("autocomplete")) == 37)

# ── the views are computed, not copied ──────────────────────────────
# Swap the table for one with a single altered entry: both views have to
# follow. A view that returned a stored literal would not.
if commands is not None and table and hasattr(commands, "telegram_view") \
        and hasattr(commands, "discord_view"):
    import dataclasses
    _orig = commands.COMMANDS
    _probe = [dataclasses.replace(c, picker_desc="PROBE", discord_desc="PROBE")
              if c.name == "status" else c for c in _orig]
    try:
        commands.COMMANDS = _probe
        _tg2 = commands.telegram_view()
        _dc2 = commands.discord_view()
    finally:
        commands.COMMANDS = _orig
    checks["both views are computed from commands.COMMANDS"] = (
        ("status", "PROBE", "help_status", "help_detail_status") in _tg2
        and any(c["name"] == "status" and c["description"] == "PROBE"
                for c in _dc2))
else:
    checks["both views are computed from commands.COMMANDS"] = False

# ── help keys exist, in every language ──────────────────────────────
LANG = os.path.join(APP, "lang")
_langs = sorted(f for f in os.listdir(LANG) if f.endswith(".json"))
_missing = []
for f in _langs:
    with open(os.path.join(LANG, f), encoding="utf-8") as fh:
        data = json.load(fh)
    for c in table:
        for k in (c.help_key, c.detail_key):
            if k is not None and k not in data:
                _missing.append((f, c.name, k))
checks["every help_key and detail_key is in en.json"] = (
    bool(table) and not [m for m in _missing if m[0] == "en.json"])
checks[f"…and in all {len(_langs)} language files"] = (
    bool(table) and len(_langs) == 16 and not _missing)
for m in _missing[:10]:
    print(f"  → {m[0]}: /{m[1]} has no {m[2]}")

# ── targeting and confirm, as declared ──────────────────────────────
_modes = tuple(getattr(commands, "TARGETING_MODES", ()) or ())
checks["every command declares a known targeting mode"] = (
    bool(table) and all(c.targeting in _modes for c in table))
_tmap = {c.name: c.targeting for c in table}
checks["…and it is the one today's dispatchers use"] = (
    _tmap == EXPECTED_TARGETING)
# No mode only a gap kept alive: "read_no_option" was /audit's until D14
# gave it Discord's host option, and went with the gap.
checks["every declared mode is one some command uses"] = (
    bool(table) and bool(_modes)
    and set(_modes) == {c.targeting for c in table})
if table and set(_modes) != {c.targeting for c in table}:
    print(f"  → declared but unused: "
          f"{sorted(set(_modes) - {c.targeting for c in table})}")
for n in sorted(set(_tmap) | set(EXPECTED_TARGETING)):
    if _tmap.get(n) != EXPECTED_TARGETING.get(n):
        print(f"  → {n}: declared {_tmap.get(n)!r}, "
              f"expected {EXPECTED_TARGETING.get(n)!r}")
checks["the commands that ask first on every channel are declared so"] = (
    bool(table) and {c.name for c in table if c.confirm} == EXPECTED_CONFIRM)


def _has_host(c):
    return any(o["name"] == "host" for o in c.discord_options)


checks["a command that names no host offers no Discord host option"] = (
    bool(table) and not [c.name for c in table
                         if c.targeting == "none" and _has_host(c)])
# The other direction: a command that targets a host offers the option.
# Two don't today, measured: Discord's /updates reads every host and
# /groups walks every host (no option for the dispatcher to read since
# D13), while Telegram narrows both with @host. /audit was a third
# until D14 gave it the option. Equality on purpose: a
# write command losing its host option goes red here, and so does one
# of these two gaining it, so whoever closes the gap updates the set.
KNOWN_NO_HOST_OPTION = {"updates", "groups"}
_targets_without_host = {c.name for c in table
                         if c.targeting != "none" and not _has_host(c)}
checks["…and every command that targets offers one, but /updates and /groups"] = (
    bool(table) and _targets_without_host == KNOWN_NO_HOST_OPTION)
if table and _targets_without_host != KNOWN_NO_HOST_OPTION:
    print(f"  → targeting without a host option: "
          f"{sorted(_targets_without_host)}, "
          f"expected {sorted(KNOWN_NO_HOST_OPTION)}")
checks["aliases are tuples and never shadow a command"] = (
    bool(table) and all(isinstance(c.aliases, tuple) for c in table)
    and not ({a for c in table for a in c.aliases} & set(names)))

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
