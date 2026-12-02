#!/usr/bin/env python3
"""A restore writes everything or nothing, and says which.

`backup.restore` writes up to eight files one after the other. Measured
on 29.11.2026 on e2844b8:

* With the data directory read-only, the restore answered
  `restored=['pinned', 'notes', 'update_windows']` and `errors=[]` —
  and nothing was on disk. Every write went through a save that printed
  the OSError and returned as if it had worked.
* Only the settings had a `try`; one write failing in the middle left the
  ones before it written and the ones after it not — half a backup on
  top of half the old state, reported as a success.
* What went in was not held to the rules the setters keep: a note of
  5000 characters stayed 5000 (`set_note` keeps 2000), an object came in
  as a note, a group waited 99999 or -5 seconds (the setter keeps
  0–600), one container sat in two groups (the setter allows one), and
  an update window `"garbage"` went into the file as it was.

What holds now: every file is planned first, from the bundle held to the
setters' rules (what cannot be used is left out and counted), then
written; a write that fails puts back every file already written, the
settings in memory and on disk, and the "settings were saved here"
marker, and the restore raises `RestoreFailed` with a sentence in the
caller's language. Telegram and Discord answer it with their "Restore
failed" line, the Web UI with `ok: false`.
"""

import contextlib
import io
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import backup  # noqa: E402
import config as cm  # noqa: E402
import container_store  # noqa: E402
from container_store import ContainerStore  # noqa: E402
from i18n import get_translator  # noqa: E402

checks = {}
Failed = getattr(backup, "RestoreFailed", None)


def _instance(saved_before=True):
    """A real Config and ContainerStore on a fresh data directory."""
    work = tempfile.mkdtemp(prefix="ds-restoretx-")
    keep = {k: os.environ.get(k) for k in ("DATA_DIR", "WEB_PASSWORD",
                                            "BOT_LABEL")}
    os.environ["DATA_DIR"] = work
    os.environ.pop("WEB_PASSWORD", None)
    os.environ.pop("BOT_LABEL", None)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            c = cm.Config.from_env()
            if saved_before:
                c.bot_label = "before"
                c.save_persistent()
                c = cm.Config.from_env()
    finally:
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    st = ContainerStore(c)
    with contextlib.redirect_stdout(io.StringIO()):
        st.save_pinned(["old"])
        st.set_note("old", "kept note")
    return c, st, work


def _bytes(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def _files(c, st):
    paths = [c.settings_file, getattr(c, "settings_seen_file", ""),
             st.pinned_file, st.autoupdate_file, st.ask_before_major_file,
             st.groups_file, st.notes_file, st.links_file,
             st.update_windows_file]
    return {p: _bytes(p) for p in paths if p}


BUNDLE = {
    "schema_version": 1,
    "settings": {"bot_label": "after", "language": "de"},
    "pinned": ["new"],
    "autoupdate": ["new"],
    "ask_major": [],
    "groups": {"g1": {"name": "media", "containers": ["new"],
                      "wait_seconds": 30}},
    "notes": {"new": "a note"},
    "links": {"new": "https://example.org/changelog"},
    "update_windows": {"new": {"start": "02:00", "end": "04:00",
                               "weekdays": [5, 6]}},
}


def _restore(bundle, c, st, fail_on=None, t=None):
    """(restored, errors, raised, printed). `fail_on`: a path whose write
    raises OSError, as a full disk or a read-only volume does."""
    real = container_store.atomic_write_json

    def _write(path, data, **kw):
        if fail_on and os.path.abspath(path) == os.path.abspath(fail_on):
            raise OSError(28, "No space left on device")
        return real(path, data, **kw)
    container_store.atomic_write_json = _write
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            try:
                r, e, _d = backup.restore(json.loads(json.dumps(bundle)), c,
                                          st, cm.PERSISTENT_KEYS, t=t)
                return r, e, None, out.getvalue()
            except Exception as ex:                       # noqa: BLE001
                return None, None, ex, out.getvalue()
    finally:
        container_store.atomic_write_json = real


def _is_failed(ex):
    return Failed is not None and isinstance(ex, Failed)


# ── a write in the middle fails ──────────────────────────────────────
c, st, work = _instance()
before = _files(c, st)
r, e, ex, _log = _restore(BUNDLE, c, st, fail_on=st.update_windows_file)
checks["a write that fails mid-way: the restore says it failed"] = (
    _is_failed(ex))
checks["…and names the file"] = ex is not None and (
    "update_windows" in str(ex))
checks["…it does not claim anything was restored"] = r is None
after = _files(c, st)
checks["…pins are as they were"] = (
    after[st.pinned_file] == before[st.pinned_file])
checks["…notes are as they were"] = (
    after[st.notes_file] == before[st.notes_file])
checks["…files that did not exist before do not exist after"] = (
    after[st.groups_file] is None and after[st.links_file] is None
    and after[st.autoupdate_file] is None)
checks["…settings.json is as it was"] = (
    after[c.settings_file] == before[c.settings_file])
checks["…and so are the settings in memory"] = (
    c.bot_label == "before" and c.language == "en")
checks["…and no temp file is left behind"] = not [
    n for n in os.listdir(work) if n.endswith(".tmp")]

# The settings write itself fails: nothing after it is written.
c, st, work = _instance()
before = _files(c, st)
r, e, ex, _log = _restore(BUNDLE, c, st, fail_on=c.settings_file)
checks["settings.json cannot be written: the restore says it failed"] = (
    _is_failed(ex))
checks["…and no other file changed"] = _files(c, st) == before
checks["…the settings in memory are back too"] = c.bot_label == "before"

# On an instance that never saved settings, a failed restore must not
# leave the marker that says it did: until F10 that marker locked a Web
# UI without a password, and a pre-3.0 data directory still reads it
# (`Config.setup_claimed`). The setup state goes back the same way
# (test_firstrun_lock).
c, st, work = _instance(saved_before=False)
seen = getattr(c, "settings_seen_file", "")
had_seen = bool(seen) and os.path.exists(seen)
r, e, ex, _log = _restore(BUNDLE, c, st, fail_on=st.links_file)
checks["a failed restore on a fresh instance: no settings.json after it"] = (
    _is_failed(ex) and not os.path.exists(c.settings_file))
checks["…and no 'settings were saved here' marker either"] = (
    not had_seen and bool(seen) and not os.path.exists(seen))

# In the caller's language.
c, st, work = _instance()
r, e, ex, _log = _restore(BUNDLE, c, st, fail_on=st.notes_file,
                          t=get_translator("de"))
de = get_translator("de")("restore_write_failed", file="container_notes.json")
checks["the failure is said in the caller's language"] = (
    ex is not None and de != "restore_write_failed" and str(ex) == de)

# ── everything written: the answer is the one it always was ─────────
c, st, work = _instance()
r, e, ex, _log = _restore(BUNDLE, c, st)
checks["a restore that works answers as before"] = (
    ex is None and r == ["settings", "pinned", "autoupdate", "ask_major",
                         "groups", "notes", "links", "update_windows"]
    and e == [])
checks["…and everything is on disk"] = (
    st.get_pinned() == ["new"] and st.get_notes() == {"new": "a note"}
    and st.get_update_window("new") == {"start": "02:00", "end": "04:00",
                                        "weekdays": [5, 6]}
    and c.bot_label == "after")

# While it writes, it holds the other files' locks: a toggle in between
# would be lost under it, or undone by a rollback.
c, st, work = _instance()
held = []
_save_pinned = st.save_pinned


def _watch(names):
    held.append(container_store.path_lock(st.notes_file)._is_owned()
                and container_store.path_lock(st.groups_file)._is_owned())
    return _save_pinned(names)


st.save_pinned = _watch
_restore(BUNDLE, c, st)
checks["while it writes one file it holds the locks of the others"] = (
    held == [True])

# ── held to the setters' rules ───────────────────────────────────────
c, st, work = _instance()
r, e, ex, _log = _restore({
    "schema_version": 1,
    "notes": {"long": "x" * 5000, "obj": {"evil": 1}, "blank": "   "},
    "groups": {"g1": {"name": "one", "containers": ["c", "d"],
                      "wait_seconds": 99999},
               "g2": {"name": "two", "containers": ["c"],
                      "wait_seconds": -5},
               "g3": {"name": "three", "containers": ["e"],
                      "wait_seconds": -5, "restart_dependents": 1},
               "g4": "garbage"},
    "update_windows": {"c": "garbage",
                       "d": {"start": "02:00", "end": "04:00",
                             "weekdays": [5, "6", 9]},
                       "e": {"start": "02:00", "end": "04:00",
                             "weekdays": ["Sat"]},
                       "f": {"start": "25:00", "end": "04:00"}},
}, c, st)
notes = st.get_notes()
groups = st.get_groups()
windows = st.get_update_windows()
checks["a note is kept to 2000 characters, as set_note keeps it"] = (
    len(notes.get("long", "")) == 2000)
checks["…a note that is not text is left out"] = "obj" not in notes
checks["…an empty one is not stored, as set_note does not store it"] = (
    "blank" not in notes)
checks["a group's wait is kept to 0–600"] = (
    groups.get("g1", {}).get("wait_seconds") == 600
    and groups.get("g3", {}).get("wait_seconds") == 0)
checks["…a container in two groups stays in the first one only"] = (
    groups.get("g1", {}).get("containers") == ["c", "d"] and "g2" not in groups)
checks["…a group that is not a group is left out"] = "g4" not in groups
checks["…and the switch is a switch"] = (
    groups.get("g3", {}).get("restart_dependents") is True)
checks["an update window that is not one is left out"] = "c" not in windows
checks["…weekdays are 0–6 and numbers, as the setter stores them"] = (
    windows.get("d") == {"start": "02:00", "end": "04:00",
                         "weekdays": [5, 6]})
checks["…weekdays that cannot be read do not become 'every day'"] = (
    "e" not in windows)
checks["…a time that is not a time is left out"] = "f" not in windows
checks["…and the restore counts what it left out, per section"] = (
    e is not None and any("notes" in x for x in e)
    and any("groups" in x for x in e)
    and any("update_windows" in x for x in e))

# ── the store's own saves say when they fail ─────────────────────────
c, st, work = _instance()
real = container_store.atomic_write_json


def _full(path, data, **kw):
    raise OSError(28, "No space left on device")


container_store.atomic_write_json = _full
try:
    with contextlib.redirect_stdout(io.StringIO()):
        a = st._save(st.pinned_file, ["x"])
        b = st._save_dict(st.notes_file, {"x": "y"})
finally:
    container_store.atomic_write_json = real
checks["a list save that fails says so (False)"] = a is False
checks["…and a dict save"] = b is False
with contextlib.redirect_stdout(io.StringIO()):
    ok = st._save(st.pinned_file, ["x"])
checks["…one that works says True"] = ok is True

# An instance open by choice restores a bundle that carries a password,
# and a later write fails. Saving the settings ends the "no password"
# choice in memory (a password is in force); the rollback has to bring
# the choice back with the password, or the instance is locked until a
# restart while the answer says everything is as it was. Measured on
# b8d5413: password back to '', web_auth_disabled stayed False.
import web_ui as _wui  # noqa: E402

c, st, work = _instance()
c.web_auth_disabled = True
with contextlib.redirect_stdout(io.StringIO()):
    c.save_persistent()
open_before = (_wui.open_right_now(c), _wui.locked_without_password(c))
disk_before = _bytes(c.settings_file)
pw_bundle = dict(BUNDLE, settings={"bot_label": "after",
                                   "web_password": "hunter2"})
r, e, ex, _log = _restore(pw_bundle, c, st, fail_on=st.update_windows_file)
checks["a failed restore over an open-by-choice instance: it says so"] = (
    _is_failed(ex) and open_before == (True, False))
checks["…the password is back to none"] = (c.web_password or "") == ""
checks["…and the instance is open again, as it was"] = (
    c.web_auth_disabled is True and _wui.open_right_now(c) is True
    and _wui.locked_without_password(c) is False)
checks["…settings.json is as it was, byte for byte"] = (
    _bytes(c.settings_file) == disk_before)


# ── the three doors say it failed ───────────────────────────────────
import types  # noqa: E402

import webprobe  # noqa: E402
import web_ui  # noqa: E402

with contextlib.redirect_stdout(io.StringIO()):
    wcfg = webprobe.real_config()
wcfg.web_auth_disabled = True
wstore = ContainerStore(wcfg)
inst = webprobe.Instance(wcfg)
inst.cls = web_ui.create_handler(
    wcfg, checker=None, bot=types.SimpleNamespace(t=None, enabled=False),
    store=wstore, restart_discord=lambda *_a, **_k: (True, "", ""))
real = container_store.atomic_write_json


def _no_notes(path, data, **kw):
    if os.path.basename(path) == os.path.basename(wstore.notes_file):
        raise OSError(28, "No space left on device")
    return real(path, data, **kw)


container_store.atomic_write_json = _no_notes
try:
    resp = inst.request("POST", "/api/backup_import",
                        headers={"Content-Type": "application/json"},
                        body=json.dumps(BUNDLE).encode())
finally:
    container_store.atomic_write_json = real
try:
    answer = json.loads(resp.text)
except ValueError:
    answer = {}
checks["the Web import answers a failed restore with ok: false"] = (
    answer.get("ok") is False and resp.status == 500
    and "container_notes.json" in str(answer.get("error")))
checks["…and its pins are as they were"] = wstore.get_pinned() == []

import telegram_bot  # noqa: E402
from discord_bot import DiscordBot  # noqa: E402

c, st, work = _instance()
tb = telegram_bot.TelegramBot.__new__(telegram_bot.TelegramBot)
tb.config, tb.store = c, st
tb.t = get_translator("en")
tb._pending_restores = {"tok": {"bundle": json.loads(json.dumps(BUNDLE)),
                                "user": "1", "created": __import__("time").time()}}
container_store.atomic_write_json = (
    lambda path, data, **kw: (_ for _ in ()).throw(OSError(28, "full"))
    if path == st.groups_file else real(path, data, **kw))
try:
    with contextlib.redirect_stdout(io.StringIO()):
        try:
            said, applied = tb._do_restore("tok")
        except Exception as ex:                          # noqa: BLE001
            said, applied = f"RAISED {ex}", None
finally:
    container_store.atomic_write_json = real
fail_en = get_translator("en")("restore_failed", error="")
checks["Telegram answers it with its 'Restore failed' line"] = (
    said.startswith(fail_en.strip()) and "groups.json" in said
    and applied is False)
checks["…and the pins behind Telegram are as they were"] = (
    st.get_pinned() == ["old"])

c, st, work = _instance()
db = DiscordBot.__new__(DiscordBot)
db.config, db.store = c, st
c.language = "en"
container_store.atomic_write_json = (
    lambda path, data, **kw: (_ for _ in ()).throw(OSError(28, "full"))
    if path == st.groups_file else real(path, data, **kw))
try:
    with contextlib.redirect_stdout(io.StringIO()):
        try:
            said = db._run_restore({"bundle": json.loads(json.dumps(BUNDLE))})
        except Exception as ex:                          # noqa: BLE001
            said = f"RAISED {ex}"
finally:
    container_store.atomic_write_json = real
checks["Discord answers it with the same line"] = (
    said.startswith(fail_en.strip()) and "groups.json" in said)
checks["…and the pins behind Discord are as they were"] = (
    st.get_pinned() == ["old"])

# The longest of these sentences — a write failed and files could not be
# put back — reaches the chat whole, with the advice at its end. Both
# chat doors cut an error to 150 characters; this sentence runs to 202
# in Italian (measured). The put-back fails as a full disk would.
_tpl = json.load(open(os.path.join(HERE, "..", "app", "lang", "it.json"),
                      encoding="utf-8")).get("restore_rollback_failed", "")
_tail = _tpl.split("{files}")[-1].strip()
_real_put_back = getattr(backup, "_put_back", None)


def _no_put_back(path, data):
    raise OSError(28, "No space left on device")


def _door(run):
    container_store.atomic_write_json = (
        lambda path, data, **kw: (_ for _ in ()).throw(OSError(28, "full"))
        if path == st.update_windows_file else real(path, data, **kw))
    backup._put_back = _no_put_back
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            try:
                return run()
            except Exception as ex:                      # noqa: BLE001
                return f"RAISED {ex}"
    finally:
        container_store.atomic_write_json = real
        if _real_put_back is None:
            del backup._put_back
        else:
            backup._put_back = _real_put_back


c, st, work = _instance()
tb = telegram_bot.TelegramBot.__new__(telegram_bot.TelegramBot)
tb.config, tb.store = c, st
tb.t = get_translator("it")
tb._pending_restores = {"tok": {"bundle": json.loads(json.dumps(BUNDLE)),
                                "user": "1", "created": __import__("time").time()}}
said = _door(lambda: tb._do_restore("tok")[0])
checks["Telegram says the whole 'could not be put back' sentence"] = (
    len(_tail) > 10 and said.rstrip().endswith(_tail))

c, st, work = _instance()
db = DiscordBot.__new__(DiscordBot)
db.config, db.store = c, st
c.language = "it"
said = _door(lambda: db._run_restore(
    {"bundle": json.loads(json.dumps(BUNDLE))}))
checks["Discord says the whole sentence too"] = (
    len(_tail) > 10 and said.rstrip().endswith(_tail))

# When files could not be put back, some may still hold the bundle's
# data, so that sentence must not open like the one for a clean rollback
# ("Nothing was restored"). Every language.
_LANG = os.path.join(HERE, "..", "app", "lang")
_same_opening = []
for _name in sorted(os.listdir(_LANG)):
    if not _name.endswith(".json"):
        continue
    _d = json.load(open(os.path.join(_LANG, _name), encoding="utf-8"))
    _rb = _d.get("restore_rollback_failed") or ""
    _wf = _d.get("restore_write_failed") or ""
    if (not _rb or not _wf
            or _rb.split("{file}")[0] == _wf.split("{file}")[0]):
        _same_opening.append(_name)
checks["'could not be put back' does not claim nothing was restored"] = (
    _same_opening == [] and len(os.listdir(_LANG)) >= 16)

sys.exit(webprobe.report(checks))
