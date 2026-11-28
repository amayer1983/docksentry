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
  removing the variable later locks rather than reopens;
* what the 2.19.x wizard left behind stays locked. The file it wrote
  ({"web_setup_done": true, "ui_mode": "simple"}) is byte for byte what
  the same tick writes on an instance whose password comes from
  WEB_PASSWORD, so it proves nothing about a choice;
* the start says once that the Web UI is open without a password;
* a Settings save that can't be written says so instead of "saved".
  A password set that way on an instance open by choice held only
  until the next start, which came back open.

Driven against the real handler with a real `Config` on temporary data
directories; restarts are a fresh `Config.from_env()` on the same one.
"""
import base64
import contextlib
import io
import json
import os
import sys
import tempfile
import types
from urllib.parse import unquote, urlencode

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


def _boot(work, password=None):
    """A start of the instance on `work`: a fresh Config from the env."""
    keep = {k: os.environ.get(k) for k in _ENV}
    for k in _ENV:
        os.environ.pop(k, None)
    os.environ["DATA_DIR"] = work
    if password:
        os.environ["WEB_PASSWORD"] = password
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            return _config_mod.Config.from_env()
    finally:
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _request(cfg, method, path, headers=None, body=b"", store=None):
    """(status, headers, body text) for one request to the real handler."""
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
    h.server = types.SimpleNamespace(
        sessions=webauth.SessionStore(idle_seconds=3600, max_seconds=86400),
        audit=None, token_seen={}, debug=False)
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


def _post(cfg, path, fields, headers=None):
    body = urlencode(fields).encode()
    return _request(cfg, "POST", path,
                    dict({"Origin": "http://x",
                          "Content-Type": "application/x-www-form-urlencoded"},
                         **(headers or {})), body)


def _basic(user, pw):
    raw = base64.b64encode(f"{user}:{pw}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


def _ticked_form(cfg):
    """What the browser submits with the box ticked: the two password
    fields are disabled by the page's JS and so not sent at all."""
    return [("web_username", cfg.web_username or ""), ("no_password", "1"),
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
lc = _boot(locked_dir)
lc.save_persistent()                    # configured once, no password
lc = _boot(locked_dir)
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
checks["what the 2.19.x wizard left behind stays locked (proves no choice)"] = (
    _locked(_boot(old_dir)))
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
cc = _boot(chat_dir)
cc.save_persistent()
cc = _boot(chat_dir)
backup.restore(bundle, cc, None, _config_mod.PERSISTENT_KEYS)
checks["a restore from chat on a locked instance does not open it"] = (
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
im_st, _h, _t = _import(mv, exported)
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
# Why the restore at boot stays shut: the copy next to the data is
# written before a request changes anything, so right after a password
# is set under Settings the newest copy is still the open one. Carried
# along, a lost settings.json would reopen an instance its owner closed.
ono = getattr(web_ui, "open_right_now", None)
_fresh = types.SimpleNamespace(web_password="", settings_quarantined=False,
                               settings_ever_saved=lambda: False)
_shut = types.SimpleNamespace(web_password="", settings_quarantined=False,
                              settings_ever_saved=lambda: True)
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
f_dir = _data_dir()
fc, _r = _wizard_ticked(f_dir)
_blocker = os.path.join(f_dir, "not-a-directory")
with open(_blocker, "w", encoding="utf-8") as f:
    f.write("")
_real_settings = fc.settings_file
fc.settings_file = os.path.join(_blocker, "settings.json")
f_st, f_hd, _t = _post(fc, "/settings", [("web_password", "hunter2")])
fc.settings_file = _real_settings
f_loc = unquote(f_hd.get("location", ""))
checks["a Settings save that can't be written does not say saved"] = (
    f_st == 303 and f_loc.startswith("/settings?error=")
    and "saved=1" not in f_loc)
checks["…it says the change holds only until the next restart"] = (
    "restart" in f_loc.lower())
checks["…and that this goes for the new password too"] = (
    "password" in f_loc.lower())
checks["…while it runs, the new password is in force"] = (
    _request(fc, "GET", "/history")[0] == 401
    and _request(fc, "GET", "/history", _basic("x", "hunter2"))[0] == 200)
f_dir2 = _data_dir()
fc2, _r = _wizard_ticked(f_dir2)
_blocker2 = os.path.join(f_dir2, "not-a-directory")
with open(_blocker2, "w", encoding="utf-8") as f:
    f.write("")
fc2.settings_file = os.path.join(_blocker2, "settings.json")
f2_st, f2_hd, _t = _post(fc2, "/settings", [("language", "de")])
f2_loc = unquote(f2_hd.get("location", ""))
checks["…without a new password it doesn't mention one"] = (
    f2_loc.startswith("/settings?error=")
    and "password" not in f2_loc.lower())

# ── the two answers agree, as functions ──────────────────────────────
obc = getattr(web_ui, "open_by_choice", None)
ns = types.SimpleNamespace(web_password="", settings_quarantined=False,
                           settings_ever_saved=lambda: True,
                           **{FLAG: True})
checks["open_by_choice is True for the tick without a password"] = (
    callable(obc) and obc(ns) is True)
checks["…and the lock stays out of its way"] = (
    web_ui.locked_without_password(ns) is False)
ns_pw = types.SimpleNamespace(web_password="x", **{FLAG: True})
checks["…but a password beats it"] = callable(obc) and obc(ns_pw) is False
ns_str = types.SimpleNamespace(web_password="", settings_quarantined=False,
                               settings_ever_saved=lambda: True,
                               **{FLAG: "yes"})
checks["…and only a real true counts, not any truthy value"] = (
    callable(obc) and obc(ns_str) is False
    and web_ui.locked_without_password(ns_str) is True)

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
