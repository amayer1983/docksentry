#!/usr/bin/env python3
"""The setup wizard's "no password" tick opens the Web UI, and keeps it open.

Since 2.19.0 an instance that was configured once and has no password
stays locked, so a lost settings file does not hand it to whoever comes
first (`test_web_auth_gate.py`). The wizard saves settings too, so the
tick that offers "run without a password" walked straight into that
lock. Measured on v2.19.2 and v2.20.0-beta.2 with the real handler on a
fresh data directory, posting exactly what the browser sends with the
box ticked (the JS disables both password fields, so neither is sent):

    POST /api/wizard   303 /?saved=1
    GET /              401 "No Web UI password is set. The Web UI stays
                       locked because this instance was configured before…"

and the same after a restart. The only way back in was WEB_PASSWORD in
the environment.

Now the tick is stored as its own state, `web_auth_disabled` in
settings.json, and the lock leaves an instance alone that carries it.
Everything else about the lock is unchanged, and this file checks the
edges of that as well:

* only the tick sets it. The Telegram and Discord restores and the
  restore at boot can't carry it in (they go through the PERSISTENT_KEYS
  allow-list, and it is not on it), so a chat user restoring a file on a
  locked instance does not open the Web UI. The restore at boot stays
  shut for a measured reason: the copy next to the data is written
  before a request changes anything, so right after a password is set
  the newest copy is still the open one;
* the Web import brings it along, but only onto an instance that is
  open right now (fresh, or open by choice), where whoever posts the
  import could tick the box just as well. Moving an open instance used
  to lock it on arrival;
* a locked instance cannot reach the wizard to tick it;
* a password ends it, from any side: the wizard, the Settings page, and
  WEB_PASSWORD in the environment, which also takes it off the disk, so
  removing the variable later locks rather than reopens. On a read-only
  data directory it can't, and the start says so in one line;
* what the 2.19.x wizard left behind ({"web_setup_done": true,
  "ui_mode": "simple"}) was kept locked in 2.19.3, because it is byte
  for byte what the same tick writes on an instance whose password
  comes from WEB_PASSWORD and so proves no choice. Since F10 it holds
  no password and no choice, so it counts as not set up and asks for
  the setup code instead (test_firstrun_lock). The tick with
  WEB_PASSWORD set on 3.0 counts as a setup, so removing the variable
  later locks;
* the start says once that the Web UI is open without a password;
* a Settings save that can't be written says so instead of "saved",
  in a box on the page, and the browser still gets to see it after the
  login a new password asks for. A password set that way on an instance
  open by choice held only until the next start, which came back open.
  The box speaks the page's language, it was fixed English;
* a backup without the choice (exported before 2.19.3) is turned away
  by a fresh instance before anything is written, with a sentence that
  says what works; a Web import that does leave an instance locked says
  so in its answer, and how to get in, instead of a plain "ok" before
  the lock.

Driven against the real handler with a real `Config` on temporary data
directories; restarts are a fresh `Config.from_env()` on the same one.
"""
import base64
import contextlib
import html
import io
import json
import os
import re
import sys
import tempfile
import types
from urllib.parse import parse_qs, urlencode, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import backup  # noqa: E402
import config as _config_mod  # noqa: E402
import container_store  # noqa: E402
import web_ui  # noqa: E402
import webauth  # noqa: E402

LANG = os.path.join(os.path.dirname(__file__), "..", "app", "lang")
with open(os.path.join(LANG, "en.json"), encoding="utf-8") as _f:
    HINT = json.load(_f).get("web_locked_no_password", "\0missing hint")

FLAG = "web_auth_disabled"
checks = {}
_ENV = ("DATA_DIR", "WEB_PASSWORD", "LANGUAGE", "WEB_USERNAME")


def _data_dir():
    return tempfile.mkdtemp(prefix="ds-wiznopw-")


def _boot(work, password=None, log=None):
    """A start of the instance on `work`: a fresh Config from the env.
    What the start prints goes to `log` (a list) when one is given."""
    keep = {k: os.environ.get(k) for k in _ENV}
    for k in _ENV:
        os.environ.pop(k, None)
    os.environ["DATA_DIR"] = work
    if password:
        os.environ["WEB_PASSWORD"] = password
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            return _config_mod.Config.from_env()
    finally:
        if log is not None:
            log.append(out.getvalue())
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _server():
    """What the HTTP server holds across requests: the sessions above all."""
    return types.SimpleNamespace(
        sessions=webauth.SessionStore(idle_seconds=3600, max_seconds=86400),
        audit=None, token_seen={}, debug=False)


def _request(cfg, method, path, headers=None, body=b"", store=None,
             server=None):
    """(status, headers, body text) for one request to the real handler.
    Pass the same `server` to keep a login across requests."""
    cls = web_ui.create_handler(cfg, checker=None,
                                bot=types.SimpleNamespace(t=None,
                                                          enabled=False),
                                store=store,
                                restart_discord=lambda *_a, **_k: None)
    h = cls.__new__(cls)
    h.path = path
    h.command = method
    h.request_version = "HTTP/1.1"
    h.requestline = f"{method} {path} HTTP/1.1"
    h.client_address = ("127.0.0.1", 0)
    h.headers = dict({"Host": "x", "Content-Length": str(len(body))},
                     **(headers or {}))
    h.rfile = io.BytesIO(body)
    h.wfile = io.BytesIO()
    h.server = server or _server()
    with contextlib.redirect_stdout(io.StringIO()), \
            contextlib.redirect_stderr(io.StringIO()):
        try:
            (h.do_GET if method == "GET" else h.do_POST)()
        except Exception as e:                              # noqa: BLE001
            return 0, {}, f"RAISED {type(e).__name__}: {e}"
    raw = h.wfile.getvalue().decode("utf-8", "replace")
    head, _sep, text = raw.partition("\r\n\r\n")
    lines = head.split("\r\n")
    try:
        status = int(lines[0].split()[1])
    except (IndexError, ValueError):
        status = 0
    hdrs = {}
    for ln in lines[1:]:
        k, _s, v = ln.partition(":")
        hdrs[k.strip().lower()] = v.strip()
    return status, hdrs, text


def _post(cfg, path, fields, headers=None, server=None):
    body = urlencode(fields).encode()
    return _request(cfg, "POST", path,
                    dict({"Origin": "http://x",
                          "Content-Type": "application/x-www-form-urlencoded"},
                         **(headers or {})), body, server=server)


def _browser(cfg, server, location, password, cookie=""):
    """Follow `location` the way a browser does, through the login page
    if one comes up, signing in with `password` and whatever the login
    form carries in `next`. Returns (status, final address, page,
    cookie)."""
    hdrs = {"Accept": "text/html"}
    if cookie:
        hdrs["Cookie"] = cookie
    store = container_store.ContainerStore(cfg)
    for _hop in range(5):
        st, hd, text = _request(cfg, "GET", location, hdrs, store=store,
                                server=server)
        if st not in (302, 303):
            return st, location, text, hdrs.get("Cookie", "")
        where = hd.get("location", "")
        if not where.startswith("/login"):
            location = where
            continue
        _st, _hd, page = _request(cfg, "GET", where, hdrs, server=server)
        m = re.search(r'name="next" value="([^"]*)"', page)
        st, hd, _t = _post(cfg, "/login",
                           [("username", cfg.web_username or ""),
                            ("password", password),
                            ("next", html.unescape(m.group(1)) if m else "/")],
                           server=server)
        if st != 302:
            return st, where, _t, ""
        hdrs["Cookie"] = hd.get("set-cookie", "").split(";")[0]
        location = hd.get("location", "/")
    return 0, location, "", ""


def _basic(user, pw):
    raw = base64.b64encode(f"{user}:{pw}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


def _ticked_form(cfg):
    """What the browser submits with the box ticked: the two password
    fields are disabled by the page's JS and so not sent at all. The
    setup code from the start log goes along; a first run asks for it."""
    return [("setup_code", web_ui.setup_code(cfg)),
            ("web_username", cfg.web_username or ""), ("no_password", "1"),
            ("language", cfg.language), ("cron_schedule", cfg.cron_schedule),
            ("discord_webhook", cfg.discord_webhook or ""),
            ("webhook_url", cfg.webhook_url or ""), ("auto_mode", "manual")]


def _settings_file(work):
    try:
        with open(os.path.join(work, "settings.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _open(cfg):
    """A page behind the gate answers without credentials (script and
    browser). /history, because it renders without Docker or a store."""
    st, _h, text = _request(cfg, "GET", "/history")
    st_b, hd_b, _t = _request(cfg, "GET", "/history", {"Accept": "text/html"})
    return (st == 200 and web_ui._e(HINT) not in text
            and st_b == 200 and "location" not in hd_b)


def _locked(cfg):
    """Refused, with the lock's own explanation."""
    st, _h, text = _request(cfg, "GET", "/")
    return st == 401 and web_ui._e(HINT) in text


def _lang(code):
    """One language file, as the app reads it."""
    path = os.path.join(os.path.dirname(__file__), "..", "app", "lang",
                        code + ".json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _startup_log(cfg):
    """What `WebUI.start` prints, with the socket and thread stood in."""
    class _Server:
        def __init__(self, *a, **k):
            pass

        def serve_forever(self):
            pass

    real = web_ui._QuietHTTPServer
    web_ui._QuietHTTPServer = _Server
    out = io.StringIO()
    try:
        ui = web_ui.WebUI(cfg, checker=None, bot=types.SimpleNamespace(t=None),
                          store=None, port=0)
        with contextlib.redirect_stdout(out):
            ui.start()
    except Exception as e:                                  # noqa: BLE001
        return f"RAISED {type(e).__name__}: {e}"
    finally:
        web_ui._QuietHTTPServer = real
    return out.getvalue()


def _open_lines(log):
    return [ln for ln in log.splitlines()
            if "without a password" in ln.lower()]


def _set_up_then_lost(work):
    """Set up once with a password, then settings.json is gone: the
    instance the lock is for. Until F10 any save stood in for "set up";
    since then only a password or the "no password" choice does
    (test_firstrun_lock)."""
    c = _boot(work)
    c.web_password = webauth.hash_password("gone")
    with contextlib.redirect_stdout(io.StringIO()):
        c.save_persistent()
    os.remove(os.path.join(work, "settings.json"))
    return _boot(work)


def _wizard_ticked(work):
    """A fresh instance on `work`, set up with the box ticked."""
    c = _boot(work)
    r = _post(c, "/api/wizard", _ticked_form(c))
    return c, r


# ── the reproduction ─────────────────────────────────────────────────
work = _data_dir()
c, (st, hd, _t) = _wizard_ticked(work)
checks["the wizard with the box ticked finishes setup (303 /?saved=1)"] = (
    st == 303 and hd.get("location") == "/?saved=1")
checks["…and the next request gets in, without a lock"] = _open(c)
checks["…the tick is stored as its own state in settings.json"] = (
    _settings_file(work).get(FLAG) is True)
c = _boot(work)
checks["…and the Web UI is still open after a restart"] = _open(c)
checks["…without the lock's explanation on the login page either"] = (
    web_ui._e(HINT) not in _request(c, "GET", "/login?next=/",
                                    {"Accept": "text/html"})[2])

# ── the start says it, once ──────────────────────────────────────────
log = _startup_log(c)
checks["the start says once that the Web UI is open without a password"] = (
    len(_open_lines(log)) == 1)
checks["…and does not call it locked"] = "locked" not in log.lower()
if len(_open_lines(log)) != 1:
    print(f"      → start printed: {log!r}")
checks["a fresh, never set up instance says nothing of the sort"] = (
    _open_lines(_startup_log(_boot(_data_dir()))) == [])
_pw = _data_dir()
checks["…nor one with a password"] = (
    _open_lines(_startup_log(_boot(_pw, password="hunter2"))) == [])

# ── the lock is unchanged for every other case ───────────────────────
locked_dir = _data_dir()
lc = _set_up_then_lost(locked_dir)
checks["an instance configured once without a password is still locked"] = (
    _locked(lc))
r = _post(lc, "/api/wizard", _ticked_form(lc))
checks["…its wizard cannot be reached to tick the box (401)"] = r[0] == 401
r = _post(lc, "/api/wizard_skip", [])
checks["…nor the skip endpoint"] = r[0] == 401
lc = _boot(locked_dir)
checks["…and it is still locked after both, and after a restart"] = (
    _locked(lc) and FLAG not in _settings_file(locked_dir))

# What 2.19.0–2.19.2 left behind after the tick. Measured on v2.19.2:
# the wizard wrote exactly this and the marker, nothing else.
old_dir = _data_dir()
with open(os.path.join(old_dir, "settings.json"), "w", encoding="utf-8") as f:
    json.dump({"web_setup_done": True, "ui_mode": "simple"}, f, indent=2)
with open(os.path.join(old_dir, ".settings_seen"), "w", encoding="utf-8") as f:
    f.write("settings.json has existed here\n")
_oc = _boot(old_dir)
checks["what the 2.19.x wizard left behind is not locked since F10: no "
       "password and no choice, so it asks for the setup code"] = (
    not _locked(_oc) and web_ui.needs_setup_code(_oc))
# …because a tick on an instance whose password came from the environment
# writes the very same file.
env_dir = _data_dir()
ec = _boot(env_dir, password="hunter2")
r = _post(ec, "/api/wizard", _ticked_form(ec), headers=_basic("x", "hunter2"))
checks["the tick with WEB_PASSWORD set does not store the open state"] = (
    r[0] == 303 and FLAG not in _settings_file(env_dir))
checks["…so removing WEB_PASSWORD afterwards locks, it does not open"] = (
    _locked(_boot(env_dir)))

# ── a backup cannot carry it ─────────────────────────────────────────
checks["the open state is not on the PERSISTENT_KEYS allow-list"] = (
    FLAG not in _config_mod.PERSISTENT_KEYS)
bundle = {"schema_version": 1,
          "settings": {FLAG: True, "web_setup_done": True}}
# The call the Telegram and Discord restores make, on a locked instance:
# the lock is the Web UI's, a chat user is not behind it.
chat_dir = _data_dir()
cc = _set_up_then_lost(chat_dir)
# A restore that stops (`RestoreFailed`) is a red check, not a crash.
try:
    backup.restore(bundle, cc, None, _config_mod.PERSISTENT_KEYS)
    _chat_went_through = True
except backup.RestoreFailed:
    _chat_went_through = False
checks["a restore from chat on a locked instance goes through"] = (
    _chat_went_through)
checks["…and does not open it"] = (
    _locked(cc) and FLAG not in _settings_file(chat_dir))
checks["…nor after a restart"] = _locked(_boot(chat_dir))
# The restore at boot, when settings.json is gone.
boot_dir = _data_dir()
bpath = os.path.join(boot_dir, "bundle.json")
with open(bpath, "w", encoding="utf-8") as f:
    json.dump(bundle, f)
with open(os.path.join(boot_dir, ".settings_seen"), "w",
          encoding="utf-8") as f:
    f.write("settings.json has existed here\n")
bc = _boot(boot_dir)
with contextlib.redirect_stdout(io.StringIO()):
    bc.restore_settings_from(bpath)
checks["the restore at boot does not carry it either"] = (
    FLAG not in _settings_file(boot_dir) and _locked(_boot(boot_dir)))

# The Web import is the one restore that may bring it along, and only
# onto an instance that is open right now (fresh, or open by choice).
# Whoever can post the import there could tick the box in the wizard
# just as well; moving an open instance used to lock it on arrival.
def _export(cfg, headers=None):
    st, _h, text = _request(cfg, "GET", "/api/backup_export", headers,
                            store=container_store.ContainerStore(cfg))
    try:
        return st, json.loads(text)
    except ValueError:
        return st, {}


def _import(cfg, bundle, headers=None):
    return _request(cfg, "POST", "/api/backup_import",
                    dict({"Origin": "http://x",
                          "Content-Type": "application/json"},
                         **(headers or {})),
                    json.dumps(bundle).encode(),
                    store=container_store.ContainerStore(cfg))


src_dir = _data_dir()
src, _r = _wizard_ticked(src_dir)
ex_st, exported = _export(src)
checks["the export of an instance open by choice carries the choice"] = (
    ex_st == 200 and exported.get("settings", {}).get(FLAG) is True)
mv_dir = _data_dir()
mv = _boot(mv_dir)
im_st, _h, mv_text = _import(mv, exported,
                             {"X-Setup-Code": web_ui.setup_code(mv)})
checks["its Web import onto a fresh instance keeps it open (no lock)"] = (
    im_st == 200 and _open(mv) and _settings_file(mv_dir).get(FLAG) is True)
checks["…after a restart too"] = _open(_boot(mv_dir))
pw_dir = _data_dir()
pc = _boot(pw_dir)
pc.web_password = webauth.hash_password("hunter2")
pc.save_persistent()
pc = _boot(pw_dir)
im_st, _h, _t = _import(pc, exported, _basic("x", "hunter2"))
pc = _boot(pw_dir)
checks["…onto an instance with a password it keeps the password"] = (
    im_st == 200 and FLAG not in _settings_file(pw_dir)
    and _request(pc, "GET", "/history")[0] == 401
    and _request(pc, "GET", "/history", _basic("x", "hunter2"))[0] == 200)
im_st, _h, _t = _import(lc, exported)
checks["…and a locked instance refuses the import (401), still locked"] = (
    im_st == 401 and _locked(_boot(locked_dir))
    and FLAG not in _settings_file(locked_dir))


# A backup without the choice onto a fresh instance: one exported before
# 2.19.3 from an instance that ran open, where nothing carried it. The
# import answered {"ok": true} with the list of what it restored, the
# page said "Restored: settings, …" and reloaded, and the reload was the
# lock (measured on 145c0ef). Locking is right, the backup proves no
# choice. But the answer has to say so, and how to get in.
def _answer(text):
    try:
        return json.loads(text)
    except ValueError:
        return {}


_LOCKED_NOTE = _lang("en").get("web_import_locked")
# Built from the export above, so an export that failed leaves no
# settings and the checks below go red instead of the procedure dying.
old_bundle = dict(exported)
old_bundle["settings"] = {k: v for k, v in
                          exported.get("settings", {}).items() if k != FLAG}
# Since the setup code, a fresh instance turns such a file away before
# anything is written (409), with a sentence that says what works; it no
# longer gets as far as the lock.
ob_dir = _data_dir()
ob = _boot(ob_dir)
ob_st, _h, ob_text = _import(ob, old_bundle,
                             {"X-Setup-Code": web_ui.setup_code(ob)})
ob_ans = _answer(ob_text)
checks["a backup without the choice, imported onto a fresh instance, "
       "is turned away before anything is written, not locked"] = (
    ob_st == 409 and ob_ans.get("ok") is False and not _locked(ob)
    and _settings_file(ob_dir) == {})
checks["…and its answer says what works instead, from the language "
       "files"] = (
    bool(_lang("en").get("web_backup_import_needs_password"))
    and ob_ans.get("error") == _lang("en").get(
        "web_backup_import_needs_password"))
# No real bundle leaves an instance locked any more (measured: the fresh
# one above is turned away, one open by choice stays open below, one
# with a password keeps it). The answer still says so if a restore ever
# does: a stand-in for `backup.restore` that saves settings without a
# password and drops the choice, in German, on an instance open by
# choice (set up, so without both it is locked; since F10 a fresh
# instance that saves neither stays open behind the setup code).
lk_dir = _data_dir()
lk, _r = _wizard_ticked(lk_dir)
_real_restore = backup.restore


def _restore_that_locks(bundle, config, store, keys, open_choice=False,
                        t=None):
    config.language = "de"
    config.web_auth_disabled = False
    config.save_persistent()
    return ["settings"], [], 0


backup.restore = _restore_that_locks
try:
    lk_st, _h, lk_text = _import(lk, {"schema_version": 1},
                                 {"X-Setup-Code": web_ui.setup_code(lk)})
finally:
    backup.restore = _real_restore
lk_ans = _answer(lk_text)
_LOCKED_DE = _lang("de").get("web_import_locked")
checks["an import that leaves the instance locked says so in its "
       "answer"] = (
    lk_st == 200 and web_ui.locked_without_password(lk)
    and _request(lk, "GET", "/")[0] == 401
    and lk_ans.get("locked") is True)
checks["…and how to get in: WEB_PASSWORD and a restart, in its own "
       "sentence from the language files"] = (
    bool(_LOCKED_NOTE) and "WEB_PASSWORD" in _LOCKED_NOTE
    and "restart" in _LOCKED_NOTE
    and bool(_LOCKED_DE) and lk_ans.get("notice") == _LOCKED_DE)
checks["…in the language the import just set (German)"] = (
    lk.language == "de" and _LOCKED_DE != _LOCKED_NOTE
    and lk_ans.get("notice") == _LOCKED_DE)
mv_ans = _answer(mv_text)
checks["…an import that leaves it open says nothing of the kind"] = (
    mv_ans.get("ok") is True and mv_ans.get("locked") is False
    and not mv_ans.get("notice"))
# The page is what shows it. No JS engine here, so this reads the
# import's code with the comments taken out: when the answer says
# locked, the notice goes up in a box that waits for the reader, before
# the reload lands on the lock page. A toast is gone before it is read.
_js = open(os.path.join(os.path.dirname(__file__), "..", "app", "static",
                        "app.js"), encoding="utf-8").read()
_m = re.search(r"function dsBackupImport\(input\) \{.*?\n\}\n", _js, re.S)
_imp_js = re.sub(r"//[^\n]*", "", _m.group(0)) if _m else ""
checks["…and the page shows that notice in a box that waits, before it "
       "reloads"] = bool(re.search(
           r"var said = \[data\.notice\]"
           r"[^\n]*\n[^\n]*\n\s*if \(said\.length\) \{\s*"
           r"alert\([^;]*said[^;]*\);\s*location\.reload\(\);\s*return;",
           _imp_js))
# Why the restore at boot stays shut: the copy next to the data is
# written before a request changes anything, so right after a password
# is set under Settings the newest copy is still the open one. Carried
# along, a lost settings.json would reopen an instance its owner closed.
ono = getattr(web_ui, "open_right_now", None)
_fresh = types.SimpleNamespace(web_password="", settings_quarantined=False,
                               settings_ever_saved=lambda: False)
_shut = types.SimpleNamespace(web_password="", settings_quarantined=False,
                              settings_ever_saved=lambda: True,
                              setup_claimed=lambda: True)
_pwd = types.SimpleNamespace(web_password="x", settings_quarantined=False,
                             settings_ever_saved=lambda: True, **{FLAG: True})
_choice = types.SimpleNamespace(web_password="", settings_quarantined=False,
                                settings_ever_saved=lambda: True,
                                **{FLAG: True})
checks["open_right_now: a fresh instance and one open by choice, yes"] = (
    callable(ono) and ono(_fresh) is True and ono(_choice) is True)
checks["…a locked instance, no"] = callable(ono) and ono(_shut) is False
checks["…one with a password, no"] = callable(ono) and ono(_pwd) is False

# ── a password ends it, from every side ──────────────────────────────
# The Settings page.
s_dir = _data_dir()
sc, _r = _wizard_ticked(s_dir)
s_st, s_hd, _t = _post(sc, "/settings", [("web_password", "hunter2")])
checks["…a Settings save that reaches the disk says saved"] = (
    s_st == 303 and s_hd.get("location") == "/settings?saved=1")
checks["a password set under Settings takes the open state off the disk"] = (
    bool(_settings_file(s_dir).get("web_password"))
    and FLAG not in _settings_file(s_dir))
checks["…and the Web UI asks for it"] = (
    _request(sc, "GET", "/history")[0] == 401
    and _request(sc, "GET", "/history", _basic("x", "hunter2"))[0] == 200)
# The wizard, run again with a password on the open instance.
w_dir = _data_dir()
wc, _r = _wizard_ticked(w_dir)
_post(wc, "/api/wizard", [("web_password", "hunter2"),
                          ("web_password_confirm", "hunter2"),
                          ("language", "en"), ("auto_mode", "manual")])
checks["a password set in the wizard ends it too"] = (
    FLAG not in _settings_file(w_dir)
    and getattr(wc, FLAG, False) is False)
# The environment.
e_dir = _data_dir()
_wizard_ticked(e_dir)
e1 = _boot(e_dir, password="hunter2")
checks["WEB_PASSWORD in the environment ends it, on the disk as well"] = (
    FLAG not in _settings_file(e_dir) and getattr(e1, FLAG, False) is False
    and _request(e1, "GET", "/")[0] == 401)
checks["…so removing the variable later locks, it does not reopen"] = (
    _locked(_boot(e_dir)))
checks["…and the rest of settings.json is left as it was"] = (
    _settings_file(e_dir).get("web_setup_done") is True
    and _settings_file(e_dir).get("ui_mode") == "simple")

# ── a save that can't reach the disk says so ─────────────────────────
# With the data directory not writable, a password set under Settings
# answered "saved" and protected the instance only until the next
# start. The open state from the tick was still on the disk, so it came
# back open while its owner believed it closed. Nothing can be written
# there, so the least the page owes is the truth. The settings file is
# pointed below a plain file, which fails for root the same way.
#
# Checked the way a browser gets it, not by reading one Location: the
# new password makes the next page ask for a login, and the first fix
# lost its message right there. The login's `next` dropped the query,
# the person landed on plain /settings, and it looked like "saved".
# And it has to stay on the page: a toast is gone after four seconds.
SAVE_FAILED = "only until the next restart"
PW_TOO = "the new password too"


def _blocked(cfg, work):
    """Point settings.json below a plain file, so no write can succeed.
    Returns the real path to put back."""
    blocker = os.path.join(work, "not-a-directory")
    with open(blocker, "w", encoding="utf-8") as f:
        f.write("")
    real = cfg.settings_file
    cfg.settings_file = os.path.join(blocker, "settings.json")
    return real


def _alert(page):
    """The text of the box on the page that says the save failed."""
    m = re.search(r'<div class="card card-warn" role="alert">(.*?)</div>',
                  page, re.S)
    return m.group(1) if m else ""


f_dir = _data_dir()
fc, _r = _wizard_ticked(f_dir)
f_srv = _server()
_real_settings = _blocked(fc, f_dir)
f_st, f_hd, _t = _post(fc, "/settings", [("web_password", "hunter2")],
                       server=f_srv)
fc.settings_file = _real_settings
f_loc = f_hd.get("location", "")
checks["a Settings save that can't be written does not say saved"] = (
    f_st == 303 and f_loc.startswith("/settings")
    and "saved=1" not in f_loc)
b_st, b_where, b_page, _c = _browser(fc, f_srv, f_loc, "hunter2")
checks["…and after the login the new password asks for, the browser "
       "lands on the address it was sent to, query and all"] = (
    b_st == 200 and b_where == f_loc)
checks["…where the page says the change holds only until the next "
       "restart"] = SAVE_FAILED in _alert(b_page)
checks["…and that this goes for the new password too"] = (
    PW_TOO in _alert(b_page))
checks["…in a box rendered with the page, not only a toast that goes"] = (
    'role="alert"' in b_page and SAVE_FAILED in _alert(b_page))
if b_st != 200 or SAVE_FAILED not in _alert(b_page):
    print(f"      → sent to {f_loc!r}, ended on {b_where!r} ({b_st})")
checks["…while it runs, the new password is in force"] = (
    _request(fc, "GET", "/history")[0] == 401
    and _request(fc, "GET", "/history", _basic("x", "hunter2"))[0] == 200)

# A password changed on an instance that already has one: the change
# signs everybody out, so the same login stands between the save and
# the message.
p_dir = _data_dir()
pc2 = _boot(p_dir)
_post(pc2, "/api/wizard", [("setup_code", web_ui.setup_code(pc2)),
                           ("web_password", "first1"),
                           ("web_password_confirm", "first1"),
                           ("language", "en"), ("auto_mode", "manual")])
p_srv = _server()
_p_st, _p_where, _p_page, _p_cookie = _browser(pc2, p_srv, "/settings",
                                               "first1")
_real_settings = _blocked(pc2, p_dir)
# Changing a password takes the current one along.
p_st, p_hd, _t = _post(pc2, "/settings", [("web_password", "second2"),
                                          ("web_password_current", "first1")],
                       headers={"Cookie": _p_cookie}, server=p_srv)
pc2.settings_file = _real_settings
pb_st, pb_where, pb_page, _c = _browser(pc2, p_srv, p_hd.get("location", ""),
                                    "second2", cookie=_p_cookie)
checks["a password changed that way on an instance with one says so "
       "too, after the new login"] = (
    _p_st == 200 and bool(_p_cookie) and p_st == 303 and pb_st == 200
    and SAVE_FAILED in _alert(pb_page) and PW_TOO in _alert(pb_page))

f_dir2 = _data_dir()
fc2, _r = _wizard_ticked(f_dir2)
_real2 = _blocked(fc2, f_dir2)
f2_st, f2_hd, _t = _post(fc2, "/settings", [("language", "de")])
f2_loc = f2_hd.get("location", "")
fc2.settings_file = _real2
_s2, _w2, f2_page, _c = _browser(fc2, _server(), f2_loc, "")


# The box speaks the page's language. It was fixed English in all 16;
# the save above switched this page to German, so the box has to be
# German too, the words from de.json and not the English ones.
_en, _de = _lang("en"), _lang("de")
_SF_KEYS = ("web_save_failed_title", "web_save_failed_text",
            "web_save_failed_password")
checks["the failed-save box has its words in en.json and de.json, "
       "translated"] = all(
    _en.get(k) and _de.get(k) and _de[k] != _en[k] for k in _SF_KEYS)


def _de_has(page, key):
    return bool(_de.get(key)) and web_ui._e(_de[key]) in _alert(page)


checks["…without a new password it says the save failed, and doesn't "
       "mention one"] = (
    "saved=1" not in f2_loc and _alert(f2_page) != ""
    and not _de_has(f2_page, "web_save_failed_password")
    and PW_TOO not in _alert(f2_page))
checks["…in the page's language: German after switching to German, "
       "title and text"] = (
    _de_has(f2_page, "web_save_failed_title")
    and _de_has(f2_page, "web_save_failed_text")
    and SAVE_FAILED not in _alert(f2_page))
g_dir = _data_dir()
gc, _r = _wizard_ticked(g_dir)
_real_g = _blocked(gc, g_dir)
g_st, g_hd, _t = _post(gc, "/settings", [("language", "de"),
                                         ("web_password", "hunter2")])
gc.settings_file = _real_g
_sg, _wg, g_page, _c = _browser(gc, _server(), g_hd.get("location", ""),
                                "hunter2")
checks["…and the sentence about the new password in German too"] = (
    _sg == 200 and _de_has(g_page, "web_save_failed_text")
    and _de_has(g_page, "web_save_failed_password")
    and PW_TOO not in _alert(g_page))
_s3, _w3, ok_page, _c = _browser(fc2, _server(), "/settings", "")
checks["…and a Settings page without a failed save shows no such box"] = (
    _s3 == 200 and _alert(ok_page) == "" and SAVE_FAILED not in ok_page)

# ── a password from the environment that can't clear the choice ──────
# WEB_PASSWORD ends the open choice and takes it off the disk. With the
# data directory read-only it can't, and the flag stays in settings.json:
# the start after the variable is removed opens the Web UI again. That
# can't be helped without a writable disk, but the start has to say it,
# not just "Failed to save settings". The disk is the stand-in here, so
# root and a CI runner see the same failure.
def _left_on_disk_lines(text):
    return [ln for ln in text.splitlines()
            if "WEB_PASSWORD" in ln and "couldn't be removed" in ln
            and "open again" in ln]


r_dir = _data_dir()
_wizard_ticked(r_dir)
_real_write = container_store.atomic_write_json


def _read_only(*_a, **_k):
    raise OSError(30, "Read-only file system")


container_store.atomic_write_json = _read_only
r_log = []
try:
    rc = _boot(r_dir, password="hunter2", log=r_log)
finally:
    container_store.atomic_write_json = _real_write
checks["WEB_PASSWORD on a read-only data dir: the password is in force"] = (
    getattr(rc, FLAG, None) is False
    and _request(rc, "GET", "/history")[0] == 401)
checks["…the open choice is still on the disk (nothing can change that)"] = (
    _settings_file(r_dir).get(FLAG) is True)
checks["…and the start says so in one line, and that without "
       "WEB_PASSWORD it opens again"] = (
    len(_left_on_disk_lines(r_log[0])) == 1)
if len(_left_on_disk_lines(r_log[0])) != 1:
    print(f"      → start printed: {r_log[0]!r}")
w_log = []
_boot(_data_dir(), password="hunter2", log=w_log)
e_log = []
_e_dir = _data_dir()
_wizard_ticked(_e_dir)
_boot(_e_dir, password="hunter2", log=e_log)
checks["…a start that could clear it, or had nothing to clear, doesn't"] = (
    _left_on_disk_lines(w_log[0]) == [] and _left_on_disk_lines(e_log[0]) == []
    and FLAG not in _settings_file(_e_dir))

# ── the two answers agree, as functions ──────────────────────────────
obc = getattr(web_ui, "open_by_choice", None)
ns = types.SimpleNamespace(web_password="", settings_quarantined=False,
                           settings_ever_saved=lambda: True,
                           setup_claimed=lambda: True,
                           **{FLAG: True})
checks["open_by_choice is True for the tick without a password"] = (
    callable(obc) and obc(ns) is True)
checks["…and the lock stays out of its way"] = (
    web_ui.locked_without_password(ns) is False)
ns_pw = types.SimpleNamespace(web_password="x", **{FLAG: True})
checks["…but a password beats it"] = callable(obc) and obc(ns_pw) is False
ns_str = types.SimpleNamespace(web_password="", settings_quarantined=False,
                               settings_ever_saved=lambda: True,
                               setup_claimed=lambda: True,
                               **{FLAG: "yes"})
checks["…and only a real true counts, not any truthy value"] = (
    callable(obc) and obc(ns_str) is False
    and web_ui.locked_without_password(ns_str) is True)

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
