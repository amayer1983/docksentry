#!/usr/bin/env python3
"""A backup import or the setup wizard that can't write the data directory says so.

Settings stopped saying "saved" for a save that never reached the disk
(`test_wizard_no_password.py`). The import and the wizard still did.
Measured on 2.19.3 and 2.20.0-beta.3 with the real handler, the data
directory set read-only (and again with a full disk, `fsync` raising
ENOSPC), on an instance that runs open by choice, importing a backup
that carries a Web UI password:

    POST /api/backup_import   200 {"ok": true, "restored": ["settings",
                              "pinned", …, "update_windows"],
                              "errors": [], "locked": false, "notice": ""}

The page said "Restored: settings, …" and reloaded into a login, the
password worked, and the next start was open again: settings.json still
said "no password". Telegram and Discord `/restore` go through the same
`backup.restore` and said "Restored" too. Every other section was
listed as restored while the log said "Permission denied" for each.

The wizard was the same on a fresh instance: 303 /?saved=1, and after a
restart it was back before the wizard.

Now the import names every section it couldn't write as an error, not
as restored, the Web answer carries the failed-save text in the page's
language, and the page shows it with the errors in a box that waits.
The wizard sends you to the failed-save box on Settings. The start line
for a `WEB_PASSWORD` that can't clear the choice no longer tells a full
disk to be made writable.

The disk fails through `os.fsync`, so it fails the same way for root and
on a CI runner.
"""
import base64
import contextlib
import errno
import html
import io
import json
import os
import re
import sys
import tempfile
import types
from urllib.parse import urlencode

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import backup  # noqa: E402
import config as _config_mod  # noqa: E402
import container_store  # noqa: E402
import web_ui  # noqa: E402
import webauth  # noqa: E402

FLAG = "web_auth_disabled"
SECTIONS = ("settings", "pinned", "autoupdate", "ask_major", "groups",
            "notes", "links", "update_windows")
checks = {}
_ENV = ("DATA_DIR", "WEB_PASSWORD", "LANGUAGE", "WEB_USERNAME")


def _lang(code):
    path = os.path.join(os.path.dirname(__file__), "..", "app", "lang",
                        code + ".json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


EN, DE = _lang("en"), _lang("de")
SAVE_FAILED = EN.get("web_save_failed_text", "\0missing")
PW_TOO = EN.get("web_save_failed_password", "\0missing")


def _data_dir():
    return tempfile.mkdtemp(prefix="ds-wfail-")


def _boot(work, password=None, log=None):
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


@contextlib.contextmanager
def _disk_fails(code=errno.EACCES):
    """Every atomic write fails at `fsync`, the way a full disk does."""
    real = os.fsync

    def _fail(_fd):
        raise OSError(code, os.strerror(code))

    os.fsync = _fail
    try:
        yield
    finally:
        os.fsync = real


def _server():
    return types.SimpleNamespace(
        sessions=webauth.SessionStore(idle_seconds=3600, max_seconds=86400),
        audit=None, token_seen={}, debug=False)


def _request(cfg, method, path, headers=None, body=b"", store=None,
             server=None):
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
    return _request(cfg, "POST", path,
                    dict({"Origin": "http://x",
                          "Content-Type": "application/x-www-form-urlencoded"},
                         **(headers or {})),
                    urlencode(fields).encode(), server=server)


def _basic(user, pw):
    raw = base64.b64encode(f"{user}:{pw}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


def _browser(cfg, server, location, password):
    """Follow `location` like a browser, through the login if one comes
    up. Returns (status, final address, page)."""
    hdrs = {"Accept": "text/html"}
    store = container_store.ContainerStore(cfg)
    for _hop in range(5):
        st, hd, text = _request(cfg, "GET", location, hdrs, store=store,
                                server=server)
        if st not in (302, 303):
            return st, location, text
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
            return st, where, _t
        hdrs["Cookie"] = hd.get("set-cookie", "").split(";")[0]
        location = hd.get("location", "/")
    return 0, location, ""


def _alert(page):
    """The failed-save box's text, unescaped."""
    m = re.search(r'<div class="card card-warn" role="alert">(.*?)</div>',
                  page, re.S)
    return html.unescape(m.group(1)) if m else ""


def _settings_file(work):
    try:
        with open(os.path.join(work, "settings.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _form(cfg, extra):
    return [("web_username", cfg.web_username or ""), *extra,
            ("language", cfg.language), ("cron_schedule", cfg.cron_schedule),
            ("discord_webhook", ""), ("webhook_url", ""),
            ("auto_mode", "manual")]


def _ticked(work):
    c = _boot(work)
    _post(c, "/api/wizard", _form(c, [("no_password", "1")]))
    return c


def _bundle(password="bundlepw", language=None):
    """A real export of an instance with a pin, an auto-update entry and
    a password, built the way /api/backup_export builds it."""
    src = _data_dir()
    s = {"web_setup_done": True, "ui_mode": "simple"}
    if password:
        s["web_password"] = webauth.hash_password(password)
    if language:
        s["language"] = language
    with open(os.path.join(src, "settings.json"), "w", encoding="utf-8") as f:
        json.dump(s, f)
    sc = _boot(src)
    st = container_store.ContainerStore(sc)
    with contextlib.redirect_stdout(io.StringIO()):
        st.save_pinned(["nginx"])
        st.save_autoupdate(["redis"])
        return backup.build(sc, st, "2.19.3")


def _import(cfg, bundle):
    st, _h, text = _request(cfg, "POST", "/api/backup_import",
                            {"Origin": "http://x",
                             "Content-Type": "application/json"},
                            json.dumps(bundle).encode(),
                            store=container_store.ContainerStore(cfg))
    try:
        return st, json.loads(text)
    except ValueError:
        return st, {"raw": text[:200]}


def _named(errors, section):
    return any(str(e).startswith(section + ":") for e in errors or [])


# ── the chat path: backup.restore as Telegram and Discord call it ────
pw_bundle = _bundle()
checks["the test bundle carries all eight sections"] = all(
    k in pw_bundle for k in SECTIONS)
for code, how in ((errno.EACCES, "read-only"), (errno.ENOSPC, "full")):
    cdir = _data_dir()
    cc = _ticked(cdir)
    out = io.StringIO()
    with _disk_fails(code), contextlib.redirect_stdout(out):
        try:
            restored, errors, _d = backup.restore(
                pw_bundle, cc, container_store.ContainerStore(cc),
                _config_mod.PERSISTENT_KEYS)
        except Exception as e:                              # noqa: BLE001
            restored, errors = [], []
            print(f"      → restore raised {type(e).__name__}: {e}")
    checks[f"restore on a {how} data directory doesn't list settings as "
           f"restored"] = "settings" not in restored
    checks[f"…it names settings as an error ({how})"] = _named(errors,
                                                               "settings")
    lost = [s for s in SECTIONS[1:] if s in restored or not _named(errors, s)]
    checks[f"…and every other section that wasn't written too ({how})"] = (
        lost == [])
    if lost:
        print(f"      → restored {restored!r}, errors {errors!r}")
ok_dir = _data_dir()
okc = _ticked(ok_dir)
with contextlib.redirect_stdout(io.StringIO()):
    ok_restored, ok_errors, _d = backup.restore(
        pw_bundle, okc, container_store.ContainerStore(okc),
        _config_mod.PERSISTENT_KEYS)
checks["a restore that could write lists all eight, no errors"] = (
    all(s in ok_restored for s in SECTIONS) and ok_errors == [])

# ── the Web import, on an instance open by choice ────────────────────
w_dir = _data_dir()
wc = _ticked(w_dir)
with _disk_fails():
    w_st, w_ans = _import(wc, pw_bundle)
checks["a Web import that couldn't write still answers (200, ok)"] = (
    w_st == 200 and w_ans.get("ok") is True)
checks["…without settings among what it restored"] = (
    isinstance(w_ans.get("restored"), list)
    and "settings" not in w_ans["restored"])
checks["…with settings among the errors"] = _named(w_ans.get("errors"),
                                                    "settings")
checks["…and a notice that the change holds only until the next restart"] = (
    SAVE_FAILED in (w_ans.get("notice") or ""))
checks["…the password too, because the backup carried one"] = (
    PW_TOO in (w_ans.get("notice") or ""))
checks["…which is in force while it runs"] = (
    _request(wc, "GET", "/history")[0] == 401
    and _request(wc, "GET", "/history", _basic("x", "bundlepw"))[0] == 200)
checks["…and the disk still says open: the next start would be"] = (
    _settings_file(w_dir).get(FLAG) is True)
n_dir = _data_dir()
nc = _ticked(n_dir)
with _disk_fails():
    n_st, n_ans = _import(nc, _bundle(password=None))
checks["a backup without a password says the save failed, not that "
       "the password is lost"] = (
    SAVE_FAILED in (n_ans.get("notice") or "")
    and PW_TOO not in (n_ans.get("notice") or ""))
g_dir = _data_dir()
gc = _ticked(g_dir)
g_st, g_ans = _import(gc, pw_bundle)
checks["an import that could write carries no such notice"] = (
    g_st == 200 and not g_ans.get("notice") and g_ans.get("errors") == [])

# ── in the language the import just set ──────────────────────────────
# The page reloads into the language from the backup, so the notice is
# in that one too, not in the one the instance had before.
de_bundle = _bundle(password=None, language="de")
de_dir = _data_dir()
dc = _boot(de_dir)                 # fresh: a backup without the choice locks it
de_st, de_ans = _import(dc, de_bundle)
checks["the locked notice comes in the backup's language (German)"] = (
    dc.language == "de" and bool(DE.get("web_import_locked"))
    and de_ans.get("notice") == DE.get("web_import_locked"))
f_dir = _data_dir()
fc = _ticked(f_dir)
with _disk_fails():
    f_st, f_ans = _import(fc, de_bundle)
checks["…and so does the failed-save notice"] = (
    bool(DE.get("web_save_failed_text"))
    and DE["web_save_failed_text"] in (f_ans.get("notice") or "")
    and SAVE_FAILED not in (f_ans.get("notice") or ""))

# ── the page shows the errors, not only "Restored" ───────────────────
_js = open(os.path.join(os.path.dirname(__file__), "..", "app", "static",
                        "app.js"), encoding="utf-8").read()
_m = re.search(r"function dsBackupImport\(input\) \{.*?\n\}\n", _js, re.S)
_imp_js = re.sub(r"//[^\n]*", "", _m.group(0)) if _m else ""
checks["the import page puts the notice and every error in the box "
       "that waits"] = bool(re.search(
           r"var said = \[data\.notice\]\.concat\(data\.errors \|\| \[\]\)",
           _imp_js)) and bool(re.search(
               r"if \(said\.length\) \{\s*alert\([^;]*said[^;]*\);\s*"
               r"location\.reload\(\);\s*return;", _imp_js))

# ── the setup wizard ─────────────────────────────────────────────────
for extra, what, label in (
        ([("web_password", "s3cret"), ("web_password_confirm", "s3cret")],
         "password", "with a password"),
        ([("no_password", "1")], "1", "with the box ticked")):
    z_dir = _data_dir()
    zc = _boot(z_dir)
    z_srv = _server()
    with _disk_fails():
        z_st, z_hd, _t = _post(zc, "/api/wizard", _form(zc, extra),
                               server=z_srv)
    z_loc = z_hd.get("location", "")
    checks[f"the wizard {label} that couldn't write doesn't say saved"] = (
        z_st == 303 and "saved=1" not in z_loc)
    b_st, b_where, b_page = _browser(zc, z_srv, z_loc, "s3cret")
    checks[f"…it lands on the failed-save box ({label})"] = (
        b_st == 200 and SAVE_FAILED in _alert(b_page))
    if what == "password":
        checks["…which says the new password holds only until a restart"] = (
            PW_TOO in _alert(b_page))
    else:
        checks["…which doesn't mention a password nobody set"] = (
            _alert(b_page) != "" and PW_TOO not in _alert(b_page))
    if b_st != 200 or SAVE_FAILED not in _alert(b_page):
        print(f"      → sent to {z_loc!r}, ended on {b_where!r} ({b_st})")
y_dir = _data_dir()
yc = _boot(y_dir)
y_st, y_hd, _t = _post(yc, "/api/wizard", _form(yc, [
    ("web_password", "s3cret"), ("web_password_confirm", "s3cret")]))
checks["a wizard that could write still says saved"] = (
    y_st == 303 and y_hd.get("location") == "/?saved=1")

# ── the start line on a full disk ────────────────────────────────────
s_dir = _data_dir()
_ticked(s_dir)
s_log = []
with _disk_fails(errno.ENOSPC):
    _boot(s_dir, password="hunter2", log=s_log)
_line = [ln for ln in s_log[0].splitlines() if "couldn't be removed" in ln]
checks["WEB_PASSWORD on a full disk: the start line says to free space, "
       "not only to make it writable"] = (
    len(_line) == 1 and "free up space" in _line[0])
if len(_line) != 1:
    print(f"      → start printed: {s_log[0]!r}")

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
