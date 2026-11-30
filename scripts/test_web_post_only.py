#!/usr/bin/env python3
"""What changes something is a POST behind the CSRF check; a GET changes
nothing.

Three paths acted on a GET: /api/check started a check (the status
page's link), /api/wizard_skip finished the setup, /logout ended the
session. Changes go through the one door the CSRF check stands in
front of now, which is the POST. What holds:

  * GET /api/check starts no check and answers 405 with `Allow: POST`
    (also from another site); POST /api/check starts one, from another
    site it is refused;
  * GET /api/wizard_skip leaves the setup as it is and sends the person
    on to the pages; POST /api/wizard_skip finishes it, with a password
    set only, and lands in the audit log like every accepted POST; from
    another site it is refused, and without a password it still sends
    the person back to the wizard;
  * GET /logout leaves the session alone; POST /logout ends it (also
    with no session left to end), from another site it is refused;
  * the controls on the pages are forms that POST: the sign-out button
    in the header and the status page's "Check Updates";
  * and no page or script links to one of the three any more.

Driven through the real handler (`webprobe`: real Config on a throwaway
data directory, real session store); the status page is rendered by the
Web action matrix's one-host setup (test_web_action_matrix.Row), because
it needs a checker, a store and a host registry.
"""

import json
import os
import re
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import webprobe as w  # noqa: E402
import web_ui  # noqa: E402

APP = os.path.join(HERE, "..", "app")
EVIL = {"Origin": "http://evil.example"}

checks = {}


class Started:
    """`Thread.start` replaced: records what would have run."""

    def __enter__(self):
        self.targets = []
        self._real = threading.Thread.start
        me = self

        def start(th):
            me.targets.append(getattr(th, "_target", None))
        threading.Thread.start = start
        return self

    def __exit__(self, *exc):
        threading.Thread.start = self._real


def settings_file(cfg):
    path = os.path.join(cfg.data_dir, "settings.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def audited(inst, action):
    return [e for e in inst.audit.entries if e["action"] == action]


# ── /api/check ───────────────────────────────────────────────────────
inst = w.Instance(w.real_config(password="pw"))
basic = w.basic("admin", "pw")
with Started() as st:
    r = inst.request("GET", "/api/check", headers=basic)
checks["GET /api/check starts no check"] = not st.targets
checks["…and answers 405, naming POST"] = (
    r.status == 405 and r.headers.get("allow") == "POST")
with Started() as st:
    r = inst.request("GET", "/api/check", headers=dict(basic, **EVIL))
checks["…also when another site sends it"] = (
    not st.targets and r.status == 405)
with Started() as st:
    r = inst.request("POST", "/api/check", headers=basic)
checks["POST /api/check starts the check and goes back to the page"] = (
    len(st.targets) == 1 and r.status == 303
    and r.headers.get("location") == "/")
with Started() as st:
    r = inst.request("POST", "/api/check", headers=dict(basic, **EVIL))
checks["…from another site it is refused and starts nothing"] = (
    not st.targets and r.status == 403)

# ── /api/wizard_skip ─────────────────────────────────────────────────
cfg = w.real_config(password="pw", setup_done=False)
inst = w.Instance(cfg)
r = inst.request("GET", "/api/wizard_skip", headers=basic)
checks["GET /api/wizard_skip leaves the setup unfinished"] = (
    cfg.web_setup_done is False
    and settings_file(cfg).get("web_setup_done") is not True)
checks["…and sends the person on to the pages"] = (
    r.status == 303 and r.headers.get("location") == "/")
r = inst.request("POST", "/api/wizard_skip", headers=dict(basic, **EVIL))
checks["POST /api/wizard_skip from another site is refused"] = (
    r.status == 403 and cfg.web_setup_done is False)
r = inst.request("POST", "/api/wizard_skip", headers=basic)
checks["POST /api/wizard_skip with a password set finishes the setup"] = (
    r.status == 303 and r.headers.get("location") == "/"
    and cfg.web_setup_done is True
    and settings_file(cfg).get("web_setup_done") is True)
checks["…and that change is in the audit log"] = (
    cfg.web_setup_done is True
    and len(audited(inst, "/api/wizard_skip")) == 1)

cfg = w.real_config(saved_once=False)
inst = w.Instance(cfg)
code = web_ui.setup_code(cfg)
r = inst.post_form("/api/wizard_skip", {"setup_code": code})
checks["without a password it still sends the person back to the wizard"] = (
    r.status == 303 and r.headers.get("location") == "/setup"
    and cfg.web_setup_done is False)

# ── /logout ──────────────────────────────────────────────────────────
inst = w.Instance(w.real_config(password="pw"))
sessions = inst.server.sessions


def signed_in():
    tok = inst.cookie_of(inst.login("admin", "pw"))
    return tok, {"Cookie": f"{web_ui.SESSION_COOKIE}={tok}"}


tok, cookie = signed_in()
r = inst.request("GET", "/logout", headers=cookie)
checks["GET /logout leaves the session alone"] = (
    sessions.validate(tok) == "admin"
    and "max-age=0" not in r.headers.get("set-cookie", "").lower())
checks["…and sends the person to the pages"] = (
    r.status == 303 and r.headers.get("location") == "/")
r = inst.request("POST", "/logout", headers=dict(cookie, **EVIL))
checks["POST /logout from another site is refused"] = (
    r.status == 403 and sessions.validate(tok) == "admin")
r = inst.request("POST", "/logout", headers=cookie)
checks["POST /logout ends the session and clears the cookie"] = (
    sessions.validate(tok) is None and r.status == 302
    and r.headers.get("location") == "/login"
    and "max-age=0" in r.headers.get("set-cookie", "").lower())
r = inst.request("POST", "/logout")
checks["…and with no session left it goes to the login page as well"] = (
    r.status == 302 and r.headers.get("location") == "/login")

# ── the controls on the pages ────────────────────────────────────────
tok, cookie = signed_in()
page = inst.request("GET", "/connections", headers=cookie).text
checks["the sign-out button is a form that POSTs /logout"] = bool(re.search(
    r'<form method="POST" action="/logout"[^>]*>\s*<button type="submit"',
    page))
checks["…and nothing on the page links to /logout"] = (
    'href="/logout"' not in page)

import test_telegram_dispatch_matrix as _tm  # noqa: E402
_tm._TMP_ROOT = tempfile.mkdtemp(prefix="post-only-")
import test_web_action_matrix as _t5  # noqa: E402
row = _t5.Row("one")
row.do(("config", "web_setup_done", True))
raw = row.request("GET", "/", b"", {})
status_page = raw.partition(b"\r\n\r\n")[2].decode("utf-8", "replace")
checks["the status page's Check Updates is a form that POSTs /api/check"] = (
    bool(re.search(r'<form method="POST" action="/api/check"[^>]*>\s*'
                   r'<button type="submit" class="btn btn-blue',
                   status_page)))
checks["…and the page links to /api/check nowhere"] = (
    "<h2" in status_page and 'href="/api/check' not in status_page)

# ── nothing links to them any more ───────────────────────────────────
srcs = {}
for rel in ("web_ui.py", "web_v2.py", "static/app.js", "static/v2.js"):
    with open(os.path.join(APP, rel), encoding="utf-8") as f:
        srcs[rel] = f.read()
links = [(rel, m.group(0)) for rel, s in srcs.items() for m in re.finditer(
    r"""(?:href=\\?["']|location(?:\.href)?\s*=\s*["'])"""
    r"""(/api/check|/api/wizard_skip|/logout)\b""", s)]
checks["no page or script links to a path only a POST serves"] = not links
if links:
    print(f"      → {links}")

sys.exit(w.report(checks))
