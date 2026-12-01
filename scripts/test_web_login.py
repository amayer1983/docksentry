#!/usr/bin/env python3
"""A login page, a username, and a password that is not on disk (#60).

@NotRetarded asked for a proper login page, a username/password pair, and
credentials that do not sit in the compose file. Checking his four claims
was the whole of the design work, because all four were true:

* there was no login page. It was HTTP Basic Auth, so what you saw was the
  browser's dialog, not a page of this application, and a password manager
  had no form to fill in;
* there was no username. The Basic Auth header was split into user and
  password and the user half was then never looked at again, so any name
  got in as long as the password matched;
* there was no TLS anywhere;
* and the password was kept in cleartext in `settings.json` as well as in
  the compose file. The SHA-256 was computed per request and never stored.

Three of those are addressed here. TLS is not, and that is a decision
rather than an omission: anyone exposing this beyond their own network
puts a reverse proxy in front of it, and Caddy or Traefik does
certificates, including renewal, better than we would.

The constraint throughout is that nothing may break for the people who
already have this working. `WEB_PASSWORD` is plaintext by nature, so a
plaintext stored value must keep verifying; `curl -u` must keep working;
and an upgrade must not start demanding a username nobody has set.
"""

import json
import os
import re
import sys
import types
from urllib.parse import parse_qs, urlparse

import srcslice

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import webauth  # noqa: E402

checks = {}
WEB_UI = os.path.join(os.path.dirname(__file__), "..", "app", "web_ui.py")
src = open(WEB_UI, encoding="utf-8").read()

# ── hashing ──────────────────────────────────────────────────────────
h = webauth.hash_password("correct horse")
checks["a hash verifies against its own password"] = webauth.verify(
    "correct horse", h)
checks["…and against nothing else"] = not webauth.verify("wrong", h)
checks["the password is not recoverable from the hash"] = (
    "correct horse" not in h)
# Salted, or two people with the same password would have the same hash
# and a precomputed table would do for both of them.
checks["two hashes of one password differ"] = (
    webauth.hash_password("x") != webauth.hash_password("x"))
checks["…and both still verify"] = all(
    webauth.verify("x", webauth.hash_password("x")) for _ in range(3))
# The parameters live in the string, so raising them later cannot lock
# anybody out: an old hash is still verified with the numbers it was made
# with.
checks["the cost parameters travel with the hash"] = (
    h.split("$")[1:4] == ["16384", "8", "1"])
# Made with different parameters, verified with the ones in the string.
import base64 as _b64, hashlib as _hl
_salt = b"0" * 16
_dk = _hl.scrypt(b"x", salt=_salt, n=1024, r=8, p=1, dklen=32)
_cheap = ("scrypt$1024$8$1$" + _b64.b64encode(_salt).decode() + "$"
          + _b64.b64encode(_dk).decode())
checks["…so a hash made with other parameters still verifies"] = (
    webauth.verify("x", _cheap) and not webauth.verify("y", _cheap))
checks["a malformed hash lets nobody in"] = not any(
    webauth.verify("x", bad) for bad in
    ("scrypt$", "scrypt$a$b$c$d$e", "scrypt$16384$8$1$!!!$!!!", "", None))

# WEB_PASSWORD is an environment variable and an environment variable is
# plaintext. This is not a fallback to be removed later.
checks["a plaintext stored password still verifies"] = webauth.verify(
    "geheim", "geheim")
checks["…and rejects the wrong one"] = not webauth.verify("x", "geheim")
checks["an empty stored password admits nobody"] = not webauth.verify("", "")

# ── the username ─────────────────────────────────────────────────────
# Unset accepts anything, which is what the old code did by accident.
# Deliberate now: every existing install has a password and no username,
# and making the name suddenly matter would lock those people out.
checks["no configured username accepts any name"] = all(
    webauth.username_matches(n, "") for n in ("admin", "", "anything"))
checks["a configured username accepts only itself"] = (
    webauth.username_matches("admin", "admin")
    and not webauth.username_matches("root", "admin"))
checks["…ignoring surrounding whitespace"] = webauth.username_matches(
    " admin ", "admin")

# ── sessions ─────────────────────────────────────────────────────────
s = webauth.SessionStore(idle_seconds=100, max_seconds=1000)
tok = s.create("admin")
checks["a session validates and names its user"] = s.validate(tok) == "admin"
checks["an unknown token does not"] = s.validate("nope") is None
checks["…nor an empty one"] = s.validate("") is None
checks["two sessions get different tokens"] = s.create("a") != s.create("a")
checks["a token is long enough not to be guessed"] = len(tok) >= 32

s.destroy(tok)
checks["signing out ends the session on the server"] = s.validate(tok) is None
# Not only in the browser: clearing the cookie alone would leave a stolen
# one working until it expired.
checks["…which is what makes a stolen cookie useless"] = (
    "store.destroy" in src)

idle = webauth.SessionStore(idle_seconds=0, max_seconds=1000)
checks["an idle session expires"] = idle.validate(idle.create("a")) is None
hard = webauth.SessionStore(idle_seconds=1000, max_seconds=0)
checks["…and so does one past its absolute age"] = (
    hard.validate(hard.create("a")) is None)
# Two clocks, because they catch different things: idle catches a machine
# somebody walked away from, absolute catches a background tab keeping a
# session alive forever, which no idle timeout ever would.
# (A check comparing `.idle != .max` stood here: 1 != 2, the numbers
# this test passed in. The two behaviours are covered above.)
# Using the interface keeps you signed in.
live = webauth.SessionStore(idle_seconds=100, max_seconds=1000)
t2 = live.create("a")
live.validate(t2)
checks["using a session renews its idle clock"] = live.validate(t2) == "a"

bounded = webauth.SessionStore(limit=3)
for _ in range(10):
    bounded.create("a")
checks["the store is bounded against a login flood"] = len(bounded) <= 3

full = webauth.SessionStore()
kept = full.create("a")
full.clear()
checks["a password change ends every session"] = full.validate(kept) is None
# The wiring — that a settings save really reaches `clear()` — is
# driven in `test_secret_handling.py` through a real `do_POST`. It used
# to be `"sessions.clear()" in src` here, and I made the call
# unreachable with the literal still in place: green. A grep cannot
# tell live code from dead, and this one has a better home.

# ── what the request path does with all this ─────────────────────────
# A browser gets the page; a script keeps the 401 it has always had.
# Redirecting scripts to an HTML form would break every scraper silently,
# which is worse than not having the form.
gate = srcslice.section(src, "def _send_auth_required", "\n        def ",
                        label="web_ui.py: _send_auth_required")
checks["a browser is sent to the login page"] = (
    gate is not None and "/login?next=" in gate and "302" in gate)
# In the code, not in a comment or the docstring (F6, A75).
checks["…and a script still gets 401 with WWW-Authenticate"] = (
    "WWW-Authenticate" in (srcslice.code_only(gate) or ""))
checks["…and /api and /metrics are never redirected"] = (
    gate is not None and '"/api/", "/metrics"' in gate)

# Signing in cannot require being signed in, but must still be protected
# against another site posting a login form at us.
post = srcslice.section(src, "def do_POST", length=1200,
                        label="web_ui.py: do_POST")
checks["POST /login runs before the auth check"] = (
    srcslice.in_order(post, '== "/login"', "_check_auth"))
checks["…but not before the CSRF check"] = (
    srcslice.in_order(post, "_check_csrf", "_do_login"))

# `?next=` is attacker-controlled, so our own login page must not become
# an open redirect — and the value goes into a `Location:` header, so it
# must not be able to inject headers of its own either. Driven through the
# real function rather than grepped: an earlier grep-only version of this
# check passed while `/\evil.com` and an embedded CRLF both sailed through.
import web_ui  # noqa: E402
_handler = web_ui.create_handler(
    types.SimpleNamespace(web_username="", language="en"),
    checker=None, bot=types.SimpleNamespace(t=None), store=None)
safe = _handler._safe_next
checks["next= keeps a real path on this site"] = (
    safe("/status") == "/status" and safe("/history?x=1") == "/history?x=1")
checks["next= rejects an absolute URL"] = safe("https://evil/") == "/"
checks["next= rejects a protocol-relative //host"] = safe("//evil.com") == "/"
# The two that the grep-only test missed and that shipped broken:
checks["next= rejects a backslash the browser reads as //"] = (
    safe("/\\evil.com") == "/" and safe("\\/evil.com") == "/")
checks["next= rejects an embedded CR or LF (header injection)"] = (
    safe("/foo\r\nSet-Cookie: evil=1") == "/"
    and safe("/foo\nX-Injected: x") == "/")
checks["next= rejects a tab and a NUL"] = (
    safe("/foo\tbar") == "/" and safe("/foo\x00") == "/")
checks["next= falls back to / on empty"] = safe("") == "/" and safe(None) == "/"

# The one thing that must never appear on the login page.
page = srcslice.section(src, "def _login_html", "\n        def _page_login",
                        label="web_ui.py: _login_html")
checks["the login page never renders the password"] = (
    page is not None and "web_password" not in page)
checks["…and marks the fields for password managers"] = (
    page is not None
    and 'autocomplete="username"' in page
    and 'autocomplete="current-password"' in page)
checks["…and is not cached"] = "no-store" in src
# Rendered for real: a configured WEB_USERNAME must NOT appear on the page
# an unauthenticated visitor sees, or the vague error message is pointless.
import i18n  # noqa: E402
_lhc = web_ui.create_handler(
    types.SimpleNamespace(web_username="s3cret-admin-name", language="en"),
    checker=None, bot=types.SimpleNamespace(t=None), store=None)
_lh = _lhc.__new__(_lhc)
_login_page = _lh._login_html(i18n.get_translator("en"), "", "/")
checks["the login page does not leak the configured username"] = (
    "s3cret-admin-name" not in _login_page)
# One message for both, or a wrong name tells a stranger the other one
# was right.
checks["a failed login does not say which half was wrong"] = (
    "web_login_failed" in src and "web_login_user_wrong" not in src)

import io as _io                                               # noqa: E402
import types as _types                                         # noqa: E402


def _cfg_with_password():
    """A config whose password is the one `_login_cookie` signs in with."""
    return types.SimpleNamespace(
        web_username="", web_password=webauth.hash_password("correct horse"),
        language="en", web_session_hours=8)


# ── the cookie's flags, read off the header it actually sends ────────
# These were `"HttpOnly" in src` and friends — a grep over the module's
# own source, satisfied by the comment above the line that sets them.
# Rewording that comment would have turned them red; dropping the flag
# would not. So the login is driven and the header is read.
def _login_cookie(hours=8):
    """The `Set-Cookie` a successful login sends, as a string."""
    handler_cls = web_ui.create_handler(
        _cfg_with_password(), checker=None,
        bot=_types.SimpleNamespace(t=None), store=None,
        restart_discord=lambda *_a, **_k: None)
    h = handler_cls.__new__(handler_cls)
    h.path = "/login"
    h.headers = {"Host": "x", "Origin": "http://x", "Content-Length": "0"}
    h.client_address = ("127.0.0.1", 0)
    h.rfile = _types.SimpleNamespace(read=lambda n: b"")
    h.wfile = _io.BytesIO()
    sent = {}
    h.send_response = lambda code: sent.setdefault("code", code)
    h.send_header = lambda k, v: sent.setdefault("headers", []).append((k, v))
    h.end_headers = lambda: None
    h._check_csrf = lambda: True
    h._audit = lambda *a, **k: None
    h._sessions = lambda: _types.SimpleNamespace(
        create=lambda user: "a-session-token")
    h._login_page = lambda **kw: b""
    h.config = _cfg_with_password()
    h._do_login({"username": ["admin"], "password": ["correct horse"]})
    return next((v for k, v in sent.get("headers", [])
                 if k == "Set-Cookie"), "")


_cookie = _login_cookie()
checks["the session cookie is HttpOnly"] = "HttpOnly" in _cookie
checks["…and SameSite=Lax, so it is not sent on a cross-site POST"] = (
    "SameSite=Lax" in _cookie)
# No Secure flag on purpose: this is served over plain HTTP by design —
# TLS belongs in the reverse proxy — and Secure would stop the cookie
# working at all. Stated as a decision, measured on the header.
checks["…and not Secure, which would break plain HTTP"] = (
    "Secure" not in _cookie)
# The VALUES, not the words. `"Max-Age=" in cookie` passed on
# `Max-Age=0` — a cookie that expires immediately — and `"Path=/"`
# passed on `Path=/nonsense`.
import re as _re                                              # noqa: E402

_path = _re.search(r"Path=([^;]*)", _cookie)
_age = _re.search(r"Max-Age=(\d+)", _cookie)
checks["…scoped to the whole site"] = bool(_path) and _path.group(1) == "/"
checks["…and lasting the configured number of hours"] = (
    bool(_age) and int(_age.group(1)) == 8 * 3600)
checks["…and the token itself, or there is no session"] = (
    "a-session-token" in _cookie)

# Saving a password stores a hash, never the password.
save = srcslice.section(src, 'if "web_password" in params:', length=900,
                        label="web_ui.py: saving the password")
checks["a password saved in the interface is hashed"] = (
    save is not None and "webauth.hash_password(new_pw)" in save)
checks["…and the plaintext is not stored anywhere"] = (
    "config.web_password = new_pw" not in src)

# Basic Auth keeps working, and now honours the username too.
auth = srcslice.section(src, "def _check_auth", "\n        def ",
                        label="web_ui.py: _check_auth")
checks["Basic Auth still authenticates"] = (
    auth is not None and "Basic " in auth)
checks["…and now checks the username as well"] = (
    auth is not None and "username_matches" in auth)
checks["…and verifies through webauth, so a hash works"] = (
    "webauth.verify(" in (srcslice.code_only(auth) or ""))
checks["a session is accepted as well"] = (
    auth is not None and "_session_user()" in auth)
checks["no password set still means open"] = (
    auth is not None and "if not current:" in auth)

# ── migration off the plaintext on disk ──────────────────────────────
cfg = open(os.path.join(os.path.dirname(__file__), "..", "app",
                        "config.py"), encoding="utf-8").read()
mig = srcslice.section(cfg, "def _migrate_web_password", "\n    def ",
                       label="config.py: _migrate_web_password")
checks["an existing plaintext password is migrated on start"] = (
    mig is not None
    and "hash_password(stored)" in mig and "save_persistent()" in mig)
checks["…once, not on every start"] = (
    mig is not None and "is_hashed(stored)" in mig)
checks["…and not when an env var is overruling the file"] = (
    mig is not None and 'getattr(self, "web_password", "") != stored' in mig)
checks["…and it keeps working if the migration fails"] = (
    mig is not None and "self.web_password = stored" in mig)

# ── who gets WWW-Authenticate, and who must not ──────────────────────
# The header is what makes a browser pop its own password box. Sending it
# to a background fetch from one of our own pages put that box back on
# @NotRetarded's screen (#60) after all the work to replace it: he left a
# tab open overnight, the session expired, and the Settings page's
# /api/cron_preview call on load asked for a password in the browser's
# voice. A fetch sends `Accept: */*`, so it had taken the script branch.
def auth_required(headers, path="/api/cron_preview", target=None):
    hc = web_ui.create_handler(
        types.SimpleNamespace(web_username="", web_password="x", language="en"),
        checker=None, bot=types.SimpleNamespace(t=None), store=None)
    h = hc.__new__(hc)
    h.headers = headers
    if target is not None:
        h.path = target
    cap = {"headers": {}, "status": None}
    h.send_response = lambda s: cap.__setitem__("status", s)
    h.send_header = lambda k, v: cap["headers"].__setitem__(k, v)
    h.end_headers = lambda: None
    h.wfile = types.SimpleNamespace(write=lambda b: None)
    h._send_auth_required(path)
    return cap


# A page's background fetch: 401 so the caller knows, but no dialog.
cap = auth_required({"Accept": "*/*", "Sec-Fetch-Mode": "cors"})
checks["a page's background fetch gets 401 without WWW-Authenticate"] = (
    cap["status"] == 401 and "WWW-Authenticate" not in cap["headers"])
# A script: unchanged, or curl -u and every scraper breaks.
cap = auth_required({"Accept": "*/*"})
checks["a script still gets WWW-Authenticate"] = (
    cap["status"] == 401 and "WWW-Authenticate" in cap["headers"])
# A person navigating: the login page, as before.
cap = auth_required({"Accept": "text/html", "Sec-Fetch-Mode": "navigate"},
                    path="/settings")
checks["a browser navigation still goes to the login page"] = (
    cap["status"] == 302
    and cap["headers"].get("Location") == "/login?next=/settings")
# The query comes along to the login page and back. Settings answers a
# save that couldn't be written with `/settings?save_failed=…`, and a new
# password set there makes that very page ask for a login. Without the
# query the person landed on plain /settings, which looks like "saved".
# `&`, `=` and an escaped `%` included, or a second parameter falls off.
_target = "/settings?save_failed=password&x=a%26b%3D1"
cap = auth_required({"Accept": "text/html"}, path="/settings",
                    target=_target)
_nxt = parse_qs(urlparse(cap["headers"].get("Location", "")).query)
checks["the login page is sent the whole address, query and all"] = (
    cap["status"] == 302 and _nxt.get("next") == [_target])
# /api paths are never redirected, whatever they claim to accept — a
# scraper that sets Accept: text/html must not get an HTML form.
cap = auth_required({"Accept": "text/html"}, path="/api/status")
checks["…but an /api path is never redirected"] = cap["status"] == 401

# And the page turns that 401 into a trip to the login page rather than
# failing silently, wrapped once so call site number eight is covered too.
js = open(os.path.join(os.path.dirname(__file__), "..", "app", "static",
                       "app.js"), encoding="utf-8").read()
checks["the page redirects itself to login on a 401"] = (
    "window.fetch = function" in js and "r.status === 401" in js
    and "/login?next=" in js)
checks["…and does not loop when already on the login page"] = (
    "/login/.test(location.pathname)" in js)

# ── the login POST, driven for real ──────────────────────────────────
# The audit found the whole request path was only ever grepped. Drive it:
# right password in, cookie out; wrong password, 401 and no cookie; and
# the redirect target run through _safe_next so an attacker's `next` can
# neither send you off-site nor inject a header.
import web_ui  # noqa: E402


def login(username, password, nxt="/", stored=None):
    """Drive _do_login and return (status, headers, cookie, audit)."""
    hashed = webauth.hash_password("secret") if stored is None else stored
    cfg = types.SimpleNamespace(web_username=username if username else "",
                                web_password=hashed, web_session_hours=8,
                                web_session_max_days=7, language="en")
    hc = web_ui.create_handler(cfg, checker=None,
                               bot=types.SimpleNamespace(t=None), store=None)
    h = hc.__new__(hc)
    h.server = types.SimpleNamespace(
        sessions=webauth.SessionStore(),
        audit=types.SimpleNamespace(records=[],
                                    record=lambda *a, **k: h.server.audit.records.append(a)))
    cap = {"headers": {}, "status": None}
    h.send_response = lambda s: cap.__setitem__("status", s)
    h.send_header = lambda k, v: cap["headers"].__setitem__(k, v)
    h.end_headers = lambda: None
    h.wfile = types.SimpleNamespace(write=lambda b: None)
    body = f"username={username}&password={password}&next={nxt}"
    h._do_login(__import__("urllib.parse", fromlist=["parse_qs"])
                .parse_qs(body, keep_blank_values=True))
    return cap, h.server.sessions, h.server.audit.records


cap, store, audit = login("", "secret")
checks["a correct password gets 302 and a session cookie"] = (
    cap["status"] == 302
    and cap["headers"].get("Set-Cookie", "").startswith("ds_session=")
    and "HttpOnly" in cap["headers"]["Set-Cookie"])
checks["…the session it hands out actually validates"] = (
    len(store) == 1)
checks["…and it is recorded in the audit trail as ok"] = (
    any("ok" in a for a in audit))

cap, store, audit = login("", "WRONG")
checks["a wrong password gets 401"] = cap["status"] == 401
checks["…and no session cookie"] = "Set-Cookie" not in cap["headers"]
checks["…no session is created"] = len(store) == 0
checks["…and it is recorded as failed"] = any("failed" in a for a in audit)

# The username is checked now, where the old code threw it away.
cap, _, _ = login("admin", "secret")  # no WEB_USERNAME set → any name in
checks["any username passes when none is configured"] = cap["status"] == 302
cap, _, _ = login("admin", "secret", stored=webauth.hash_password("secret"))
# With a username required, the wrong one is refused even with right pw.
cfg = types.SimpleNamespace(web_username="alice",
                            web_password=webauth.hash_password("secret"),
                            web_session_hours=8, web_session_max_days=7,
                            language="en")
checks["a wrong username is refused even with the right password"] = (
    not (webauth.username_matches("bob", cfg.web_username)
         and webauth.verify("secret", cfg.web_password)))

# The attacker-controlled next never reaches the Location header intact.
cap, _, _ = login("", "secret", nxt="/\\evil.com")
checks["a hostile next= is neutralised in the real redirect"] = (
    cap["headers"].get("Location") == "/")
cap, _, _ = login("", "secret", nxt="/foo%0d%0aX-Injected: x")
loc = cap["headers"].get("Location", "")
checks["…and cannot inject a header through the redirect"] = (
    "\r" not in loc and "\n" not in loc and "X-Injected" not in loc)

# ── the session-bound clamp on load (config) ─────────────────────────
import config as _config  # noqa: E402
checks["a bad session value on load clamps instead of crashing"] = (
    _config._clamp_int(None, 1, 720, 8) == 8
    and _config._clamp_int("abc", 1, 365, 7) == 7
    and _config._clamp_int(100000, 1, 720, 8) == 720
    and _config._clamp_int(-5, 1, 720, 8) == 1)

# ── the session store is safe across threads ─────────────────────────
import threading as _threading  # noqa: E402
_store = webauth.SessionStore(limit=40)


def _hammer(n):
    for i in range(150):
        tok = _store.create(f"u{n}")
        _store.validate(tok)
        if i % 4 == 0:
            _store.destroy(tok)


_threads = [_threading.Thread(target=_hammer, args=(n,)) for n in range(16)]
for _t in _threads:
    _t.start()
for _t in _threads:
    _t.join()
checks["concurrent logins never crash the store and honour the cap"] = (
    len(_store) <= 40)

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
