#!/usr/bin/env python3
"""settings.json is checked key by key when it is loaded.

Every value in settings.json used to be taken as it stood. Measured on
29.11.2026 on e2844b8, with a hand-edited file: `monitor_interval_seconds:
"abc"`, `cron_schedule: "nonsense-value"`, `auto_cleanup: "maybe"` and
`exclude_containers: {"x": 1}` all came through `Config.from_env()`
unchanged, and nothing in the start log said a word. The monitor then
multiplies a string, the schedule never fires, and "maybe" is a string
that reads as yes.

What holds now (`check_setting`): each saved value must have the type of
its setting; a number is held to the setting's range; the schedule must
be a schedule the scheduler can run. A value that can be read as what
was meant is converted and said ("true" as a switch, "120" as a number,
"a, b" as a list); one that cannot is not applied, the value from the
environment stays, and the start log names the key — the value only for
settings whose values may be logged at all.

Three settings decide who gets in: the Web UI sign-in, the two allow
lists and the API tokens. For those, "the value from the environment" is
usually empty, which means "everyone" or "no password" — so a damaged
value there is said and left as it is, never swapped for the open one.
An allow list none of whose entries is a name counts as damaged, not as
emptied — empty is the open value.

The same check runs on a restored bundle's settings: a value that cannot
be used is not applied, the current one stays, and the restore says so.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import config as cm  # noqa: E402

checks = {}
ENV_NAMES = ("DATA_DIR", "MONITOR_INTERVAL", "CRON_SCHEDULE", "AUTO_CLEANUP",
             "EXCLUDE_CONTAINERS", "TELEGRAM_ALLOWED_USERS", "SMTP_PASSWORD",
             "WEB_PASSWORD", "DISK_WARN_PERCENT", "WEEKLY_REPORT")


def _load(saved):
    """A real Config from_env() over a settings.json holding `saved`.
    (config, start log)."""
    work = tempfile.mkdtemp(prefix="ds-setcheck-")
    with open(os.path.join(work, "settings.json"), "w",
              encoding="utf-8") as f:
        json.dump(saved, f)
    keep = {k: os.environ.get(k) for k in ENV_NAMES}
    for k in ENV_NAMES:
        os.environ.pop(k, None)
    os.environ["DATA_DIR"] = work
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            c = cm.Config.from_env()
    finally:
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return c, out.getvalue()


def _said(log, key):
    return [ln for ln in log.splitlines() if key in ln and "settings" in ln]


base, base_log = _load({})
DEF = {k: getattr(base, k) for k in cm.PERSISTENT_KEYS}

# ── values that cannot be used ───────────────────────────────────────
c, log = _load({"monitor_interval_seconds": "abc",
                "cron_schedule": "nonsense-value",
                "auto_cleanup": "maybe",
                "exclude_containers": {"x": 1},
                "bot_label": ["a"]})
checks["a number that is not one is not applied"] = (
    c.monitor_interval_seconds == DEF["monitor_interval_seconds"])
checks["…and the start log names it"] = bool(
    _said(log, "monitor_interval_seconds"))
checks["a schedule the scheduler cannot run is not applied"] = (
    c.cron_schedule == DEF["cron_schedule"])
checks["…the start log names that one too"] = bool(
    _said(log, "cron_schedule"))
checks["a switch that is neither on nor off is not applied"] = (
    c.auto_cleanup is DEF["auto_cleanup"])
checks["…and named"] = bool(_said(log, "auto_cleanup"))
checks["a list that is an object is not applied"] = (
    c.exclude_containers == DEF["exclude_containers"])
checks["…and names it"] = bool(_said(log, "exclude_containers"))
checks["a text setting that is a list is not applied"] = (
    c.bot_label == DEF["bot_label"])

# ── values that can be read as what was meant ────────────────────────
c, log = _load({"monitor_interval_seconds": "120",
                "auto_cleanup": "true",
                "exclude_containers": "db, cache",
                "disk_warn_percent": 500,
                "weekly_report_enabled": 1})
checks["a number written as text is read as the number"] = (
    c.monitor_interval_seconds == 120)
checks["…and said"] = bool(_said(log, "monitor_interval_seconds"))
checks["\"true\" is read as on, and said"] = (
    c.auto_cleanup is True and bool(_said(log, "auto_cleanup")))
checks["a list written as text is read as the list"] = (
    c.exclude_containers == ["db", "cache"])
checks["a number above its range is held to it, and said"] = (
    c.disk_warn_percent == cm.INT_RANGES["disk_warn_percent"][1]
    and bool(_said(log, "disk_warn_percent")))
checks["1 as a switch is on"] = c.weekly_report_enabled is True

# ── a sound file: applied as it is, nothing said ─────────────────────
c, log = _load({"monitor_interval_seconds": 600,
                "cron_schedule": "30 4 * * 1-5",
                "auto_cleanup": True,
                "exclude_containers": ["db"],
                "telegram_topic_id": "17",
                "bot_label": "nas"})
checks["a sound settings.json is applied as it is"] = (
    c.monitor_interval_seconds == 600 and c.cron_schedule == "30 4 * * 1-5"
    and c.auto_cleanup is True and c.exclude_containers == ["db"]
    and c.telegram_topic_id == "17" and c.bot_label == "nas")
checks["…and the start log says nothing about it"] = not any(
    "settings.json:" in ln for ln in log.splitlines())

c, log = _load({"telegram_topic_id": 17})
checks["a topic id saved as a number is the same id as text"] = (
    c.telegram_topic_id == "17")

# ── who gets in: said, never swapped for the open value ──────────────
c, log = _load({"telegram_allowed_users": {"123": True}})
checks["a damaged allow list is left as it is, not emptied"] = (
    c.telegram_allowed_users == {"123": True})
checks["…and the start log says so"] = bool(
    _said(log, "telegram_allowed_users"))

# A list whose entries are none of them names. Leaving those out would
# empty it, and an empty allow list lets everyone in. Measured on b8d5413:
# [{"id": "111"}] came out as [].
# Driven through the two gates themselves, with the counter-check that
# the listed user still gets in where there is one.
from discord_bot import DiscordBot  # noqa: E402
from telegram_bot import TelegramBot  # noqa: E402


def _discord_lets_in(cfg, uid):
    b = DiscordBot.__new__(DiscordBot)
    b.config, b.guild_id, b.log = cfg, "g1", (lambda *_a, **_k: None)
    return b._authorized({"guild_id": "g1", "type": 2,
                          "member": {"user": {"id": uid}}})


def _telegram_lets_in(cfg, uid):
    b = TelegramBot.__new__(TelegramBot)
    b.config = cfg
    cfg.chat_id, cfg.debug = "42", False
    with contextlib.redirect_stdout(io.StringIO()):
        return b._check_auth("42", uid)


c, log = _load({"discord_allowed_users": [{"id": "111"}]})
checks["an allow list of no names is not emptied on load"] = (
    c.discord_allowed_users != [])
checks["…a stranger does not pass the Discord gate"] = (
    _discord_lets_in(c, "999") is False)
checks["…and the start log names the allow list"] = bool(
    _said(log, "discord_allowed_users"))
for raw in ([12345.0], [None]):
    c, log = _load({"telegram_allowed_users": raw})
    checks[f"a Telegram allow list {raw!r} does not let a stranger in"] = (
        c.telegram_allowed_users != []
        and _telegram_lets_in(c, "999") is False)
c, log = _load({"discord_allowed_users": [{"id": "111"}, "222"]})
checks["one name among the entries: the list keeps that name"] = (
    c.discord_allowed_users == ["222"]
    and _discord_lets_in(c, "222") is True
    and _discord_lets_in(c, "999") is False)

# ── secrets stay out of the log ──────────────────────────────────────
c, log = _load({"smtp_password": ["hunter2-in-a-list"]})
checks["a secret of the wrong type is named"] = bool(
    _said(log, "smtp_password"))
checks["…without its value"] = "hunter2" not in log

# ── restore runs the same check ──────────────────────────────────────
import backup  # noqa: E402
from container_store import ContainerStore  # noqa: E402

work = tempfile.mkdtemp(prefix="ds-setcheck-")
scfg = types.SimpleNamespace()
for stem in ("pinned", "autoupdate", "update_windows", "ask_before_major",
             "trust_running", "cooldown", "protect_stop", "major_pending",
             "groups", "notes", "links"):
    setattr(scfg, f"{stem}_file", os.path.join(work, f"{stem}.json"))
store = ContainerStore(scfg)
c, _log = _load({})
c.monitor_interval_seconds = 300
c.bot_label = "before"
with contextlib.redirect_stdout(io.StringIO()):
    restored, errors, _ = backup.restore(
        {"settings": {"monitor_interval_seconds": "abc",
                      "cron_schedule": "nonsense-value",
                      "bot_label": "after"}},
        c, store, cm.PERSISTENT_KEYS)
checks["a restored setting that cannot be used is not applied"] = (
    c.monitor_interval_seconds == 300
    and c.cron_schedule == DEF["cron_schedule"])
checks["…the usable ones are"] = c.bot_label == "after"
checks["…and the restore names the ones it left out"] = any(
    "monitor_interval_seconds" in e for e in errors) and any(
    "cron_schedule" in e for e in errors)
with open(c.settings_file, encoding="utf-8") as f:
    on_disk = json.load(f)
checks["…and settings.json does not get them either"] = (
    on_disk.get("monitor_interval_seconds") != "abc"
    and on_disk.get("cron_schedule") != "nonsense-value")

# An allow list of no names in a bundle does not become "everyone": it is
# not restored, the current list stays, and the restore names it.
c, _log = _load({})
c.discord_allowed_users = ["111"]
with contextlib.redirect_stdout(io.StringIO()):
    restored, errors, _ = backup.restore(
        {"settings": {"discord_allowed_users": [{"id": "111"}]}},
        c, store, cm.PERSISTENT_KEYS)
checks["a restored allow list of no names does not open the gate"] = (
    c.discord_allowed_users == ["111"]
    and _discord_lets_in(c, "999") is False)
checks["…and the restore names it"] = any(
    "discord_allowed_users" in e for e in errors)

# The boot-time restore from the local copy (settings.json gone).
c, _log = _load({})
copy = os.path.join(tempfile.mkdtemp(prefix="ds-setcheck-"), "copy.json")
with open(copy, "w", encoding="utf-8") as f:
    json.dump({"schema_version": 1,
               "settings": {"monitor_interval_seconds": "abc",
                            "bot_label": "from-copy"}}, f)
out = io.StringIO()
with contextlib.redirect_stdout(out):
    keys = c.restore_settings_from(copy)
checks["the start's restore from the local copy checks each value too"] = (
    c.monitor_interval_seconds == DEF["monitor_interval_seconds"]
    and c.bot_label == "from-copy" and keys == ["bot_label"])
checks["…and says which one it did not restore"] = (
    "monitor_interval_seconds" in out.getvalue())

c, _log = _load({})
c.telegram_allowed_users = ["111"]
with open(copy, "w", encoding="utf-8") as f:
    json.dump({"schema_version": 1,
               "settings": {"telegram_allowed_users": [None]}}, f)
with contextlib.redirect_stdout(io.StringIO()):
    c.restore_settings_from(copy)
checks["the start's restore does not empty an allow list either"] = (
    c.telegram_allowed_users == ["111"]
    and _telegram_lets_in(c, "999") is False)

# The same with nothing to keep: at the start and on a new instance the
# current lists are the environment's, which here are empty — "everyone".
# Leaving the bundle's value out would open the gate; it is taken as it
# is instead, the way a load takes it.
c, _log = _load({})
with open(copy, "w", encoding="utf-8") as f:
    json.dump({"schema_version": 1,
               "settings": {"discord_allowed_users": [{"id": "111"}],
                            "telegram_allowed_users": [12345.0]}}, f)
out = io.StringIO()
with contextlib.redirect_stdout(out):
    keys = c.restore_settings_from(copy)
checks["the start's restore over empty lists keeps the gates closed"] = (
    _discord_lets_in(c, "999") is False
    and _telegram_lets_in(c, "999") is False)
checks["…takes both lists as the copy has them"] = (
    c.discord_allowed_users == [{"id": "111"}]
    and c.telegram_allowed_users == [12345.0]
    and keys == ["discord_allowed_users", "telegram_allowed_users"])
checks["…and the start log names them"] = (
    "discord_allowed_users" in out.getvalue()
    and "telegram_allowed_users" in out.getvalue())
with open(c.settings_file, encoding="utf-8") as f:
    on_disk = json.load(f)
checks["…and settings.json holds them too"] = (
    on_disk.get("discord_allowed_users") == [{"id": "111"}])

c, _log = _load({})
with contextlib.redirect_stdout(io.StringIO()):
    restored, errors, _ = backup.restore(
        {"settings": {"discord_allowed_users": [{"id": "111"}]}},
        c, store, cm.PERSISTENT_KEYS)
checks["a restore onto a new instance keeps the gate closed"] = (
    c.discord_allowed_users == [{"id": "111"}]
    and _discord_lets_in(c, "999") is False)
from i18n import get_translator  # noqa: E402
checks["…and the answer says the list is taken as it is"] = (
    get_translator("en")("restore_settings_as_is",
                         keys="discord_allowed_users") in errors
    and not any(e.startswith("settings left out") for e in errors))

# The whole chain the app can walk by itself: a list of no names in
# settings.json, the local copy taken from it, settings.json lost, and
# the start that puts it back from that copy.
c, _log = _load({"discord_allowed_users": [{"id": "111"}]})
with contextlib.redirect_stdout(io.StringIO()):
    written = backup.write_local(c, store, "test")
os.remove(c.settings_file)
keep = {k: os.environ.get(k) for k in ENV_NAMES + ("DISCORD_ALLOWED_USERS",)}
for k in keep:
    os.environ.pop(k, None)
os.environ["DATA_DIR"] = c.data_dir
try:
    with contextlib.redirect_stdout(io.StringIO()):
        c2 = cm.Config.from_env()
        newest = backup.newest_local(c2)
        c2.restore_settings_from(newest)
finally:
    for k, v in keep.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
checks["settings.json lost after a list of no names: the gate stays shut"] = (
    bool(written) and bool(newest)
    and _discord_lets_in(c2, "999") is False)

sys.exit(__import__("webprobe").report(checks))
