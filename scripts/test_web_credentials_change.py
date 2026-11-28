#!/usr/bin/env python3
"""The Web UI password and username change only with the current password.

While a password is set:

  * a new password or a different username needs `web_password_current`
    on the same form, and it has to verify; otherwise nothing of that
    save is applied and the page says why, in the configured language;
  * a wrong current password counts as a failed sign-in, so the field
    cannot be used to guess the password at leisure;
  * a save that leaves password and username alone needs nothing new;
  * after the setup is done, /api/wizard does not change them at all —
    that is what Settings is for.

Without a password set (a first run) none of this applies: the first
password needs no old one.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import webprobe as w  # noqa: E402
import web_ui  # noqa: E402
import webauth  # noqa: E402
from urllib.parse import unquote_plus  # noqa: E402

web_ui.FAILED_SIGNIN_DELAY = 0.0
EN, DE = w.lang("en"), w.lang("de")
REFUSED = EN.get("web_password_current_wrong", "\0missing refusal")
REFUSED_DE = DE.get("web_password_current_wrong", "\0missing refusal de")
PAUSED = EN.get("web_login_paused", "\0missing paused text")

checks = {}


def pw_is(inst, pw):
    return webauth.verify(pw, getattr(inst.cfg, "web_password", "") or "")


def error_of(resp):
    loc = resp.headers.get("location", "")
    if "error=" not in loc:
        return ""
    return unquote_plus(loc.split("error=", 1)[1].split("&", 1)[0])


def fresh(**kw):
    kw.setdefault("password", "hunter2")
    return w.Instance(w.real_config(**kw))


AUTH = w.basic("admin", "hunter2")

# ── the password ─────────────────────────────────────────────────────
inst = fresh()
r = inst.post_form("/settings", {"settings_page": "1",
                                 "web_password": "other-pw"}, headers=AUTH)
checks["a new password without the current one is not taken"] = (
    pw_is(inst, "hunter2") and not pw_is(inst, "other-pw"))
checks["…and the page says why"] = (
    r.status in (302, 303) and error_of(r) == REFUSED)
if not pw_is(inst, "hunter2"):
    print(f"      → {r!r}")

r = inst.post_form("/settings", {"settings_page": "1",
                                 "web_password": "other-pw",
                                 "web_password_current": "guess"},
                   headers=AUTH)
checks["…nor with a wrong current one"] = (
    pw_is(inst, "hunter2") and error_of(r) == REFUSED)

r = inst.post_form("/settings", {"settings_page": "1",
                                 "web_password": "other-pw",
                                 "language": "de"}, headers=AUTH)
checks["a refused save applies none of its other fields either"] = (
    inst.cfg.language == "en")

sess = inst.server.sessions
tok = sess.create("admin")
r = inst.post_form("/settings", {"settings_page": "1",
                                 "web_password": "newpw",
                                 "web_password_current": "hunter2"},
                   headers=AUTH)
checks["with the current password, the new one is taken"] = (
    pw_is(inst, "newpw") and not pw_is(inst, "hunter2")
    and error_of(r) == "")
checks["…and the old sessions still end"] = sess.validate(tok) is None

# ── the username ─────────────────────────────────────────────────────
inst = fresh()
r = inst.post_form("/settings", {"settings_page": "1",
                                 "web_username": "bob"}, headers=AUTH)
checks["a different username without the current password is not taken"] = (
    (inst.cfg.web_username or "") == "" and error_of(r) == REFUSED)
r = inst.post_form("/settings", {"settings_page": "1",
                                 "web_username": "alice",
                                 "web_password_current": "hunter2"},
                   headers=AUTH)
checks["…with it, it is"] = inst.cfg.web_username == "alice"
r = inst.post_form("/settings", {"settings_page": "1",
                                 "web_username": "alice",
                                 "language": "de"},
                   headers=w.basic("alice", "hunter2"))
checks["a save that leaves both alone needs nothing new"] = (
    inst.cfg.language == "de" and error_of(r) == ""
    and inst.cfg.web_username == "alice")
r = inst.post_form("/settings", {"settings_page": "1",
                                 "web_username": " alice ",
                                 "web_password": "",
                                 "language": "en"},
                   headers=w.basic("alice", "hunter2"))
checks["…and an empty password field and the same name, spaced, are "
       "no change"] = inst.cfg.language == "en" and error_of(r) == ""

# ── wrong current passwords count as failed sign-ins ─────────────────
inst = fresh()
# Through a session, which is never paused itself — so what answers is
# the Settings page, not the gate in front of it.
_jar = {"Cookie": f"{web_ui.SESSION_COOKIE}="
                  + inst.cookie_of(inst.login("admin", "hunter2",
                                              addr="10.2.0.1"))}
for _ in range(5):
    inst.post_form("/settings", {"settings_page": "1",
                                 "web_password": "x",
                                 "web_password_current": "guess"},
                   headers=_jar, addr="10.2.0.1")
r = inst.post_form("/settings", {"settings_page": "1",
                                 "web_password": "x",
                                 "web_password_current": "hunter2"},
                   headers=_jar, addr="10.2.0.1")
checks["after five wrong current passwords, the right one waits too"] = (
    pw_is(inst, "hunter2") and error_of(r).startswith(
        PAUSED.split("{", 1)[0].strip() or "\0"))
r = inst.login("admin", "hunter2", addr="10.2.0.1")
checks["…and so does signing in from there"] = (
    r.status == 429 and r.headers.get("retry-after") == "60")

# ── the configured language ──────────────────────────────────────────
inst = fresh(language="de")
r = inst.post_form("/settings", {"settings_page": "1",
                                 "web_password": "other-pw"}, headers=AUTH)
checks["the refusal is in the configured language"] = (
    REFUSED_DE != REFUSED and error_of(r) == REFUSED_DE)

# ── no password yet: the first one needs no old one ──────────────────
first = w.Instance(w.real_config(saved_once=False))
r = first.post_form("/settings", {"settings_page": "1",
                                  "web_password": "first",
                                  "setup_code": web_ui.setup_code(first.cfg)})
checks["without a password set, the first one is taken as before"] = (
    pw_is(first, "first") and error_of(r) == "")

# ── the wizard after setup ───────────────────────────────────────────
inst = fresh()
r = inst.post_form("/api/wizard", {"web_password": "other-pw",
                                   "web_password_confirm": "other-pw",
                                   "language": "de",
                                   "auto_mode": "manual"}, headers=AUTH)
checks["after setup, the wizard does not change the password"] = (
    pw_is(inst, "hunter2") and not pw_is(inst, "other-pw"))
checks["…says why, on the Settings page"] = (
    r.headers.get("location", "").startswith("/settings")
    and error_of(r) == REFUSED)
checks["…and applies nothing else of it"] = inst.cfg.language == "en"
r = inst.post_form("/api/wizard", {"no_password": "1",
                                   "web_username": "bob",
                                   "auto_mode": "manual"}, headers=AUTH)
checks["…nor the username"] = (inst.cfg.web_username or "") == ""

before = w.Instance(w.real_config(password="hunter2", setup_done=False))
r = before.post_form("/api/wizard", {"web_password": "mine",
                                     "web_password_confirm": "mine",
                                     "web_username": "chef",
                                     "auto_mode": "manual"}, headers=AUTH)
checks["during the setup, the wizard still sets them"] = (
    pw_is(before, "mine") and before.cfg.web_username == "chef")

# ── the field ────────────────────────────────────────────────────────


def settings_html(inst):
    h = inst.cls.__new__(inst.cls)
    out = {}
    h._send_html = lambda html, status=200: out.update(html=html)
    h._render_page = lambda content, active=None: content
    h._windows_html = lambda t: ""
    h._maint_mode_html = lambda t: ""
    h.headers = {}
    h.path = "/settings"
    try:
        h._page_settings()
    except Exception as e:                                  # noqa: BLE001
        return f"RAISED {type(e).__name__}: {e}"
    return out.get("html", "")


html = settings_html(fresh())
field = 'name="web_password_current"'
checks["Settings asks for the current password next to the new one"] = (
    field in html and html.find('name="web_password"') < html.find(field)
    < html.find('name="web_username"'))
_tag = html[html.rfind("<input", 0, html.find(field)):][:300]
checks["…as an empty password field a password manager fills"] = (
    'type="password"' in _tag and 'value=""' in _tag
    and 'autocomplete="current-password"' in _tag
    and 'form="settings-form"' in _tag)
checks["…with its label in the configured language"] = (
    web_ui._e(EN.get("web_password_current_label", "\0")) in html)
html = settings_html(w.Instance(w.real_config(saved_once=False)))
checks["…and not when there is no password to know"] = (
    "<input" in html and field not in html)

sys.exit(w.report(checks))
