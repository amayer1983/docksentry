#!/usr/bin/env python3
"""Every answer of the Web UI carries the browser security headers.

What holds:

  * each kind of response — a page, the login page, a static file, JSON,
    a redirect, the 401/403/404/405/413/429 answers and one written by
    `send_error` — carries Content-Security-Policy, X-Frame-Options,
    X-Content-Type-Options and Referrer-Policy, each exactly once;
  * the policy keeps the page out of frames (`frame-ancestors 'none'`
    and `X-Frame-Options: DENY`), loads scripts, styles and everything
    else only from the Web UI itself, allows no plugins and no `<base>`,
    and lets forms post only back to it;
  * `Referrer-Policy: same-origin`: a link to another site gets no
    Referer, while a request to the Web UI itself keeps it — the CSRF
    check falls back to the Referer when a browser sends no Origin;
  * the pages fit that policy: every script, stylesheet, icon and image
    the rendered pages load, every form they post and every path the
    scripts fetch is the Web UI's own (an image may also be `data:`,
    which the policy allows for images only);
  * through a real socket the headers arrive too, on a page and on a
    `send_error` answer.

Driven through the real handler (`webprobe`: real Config on a throwaway
data directory) and once through the real `_QuietHTTPServer` on
127.0.0.1.
"""

import http.client
import os
import re
import sys
import threading
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import webprobe as w  # noqa: E402
import web_ui  # noqa: E402
import webauth  # noqa: E402

APP = os.path.join(HERE, "..", "app")
NAMES = ("Content-Security-Policy", "X-Frame-Options",
         "X-Content-Type-Options", "Referrer-Policy")

checks = {}
web_ui.FAILED_SIGNIN_DELAY = 0


def sent(resp, name):
    """The values of header `name`, as often as it was sent."""
    low = name.lower()
    return [ln.partition(":")[2].strip() for ln in getattr(
        resp, "head_lines", []) if ln.partition(":")[0].strip().lower() == low]


def carries_all(resp):
    return resp.status > 0 and all(len(sent(resp, n)) == 1 for n in NAMES)


# ── one of each kind of answer ───────────────────────────────────────
pw = w.Instance(w.real_config(password="pw"))
basic = w.basic("admin", "pw")
login = pw.login("admin", "pw")
cookie = {"Cookie": f"{web_ui.SESSION_COOKIE}={pw.cookie_of(login)}"}
answers = {
    "the login page": pw.request("GET", "/login"),
    "a page": pw.request("GET", "/connections", headers=cookie),
    "a stylesheet": pw.request("GET", "/static/app.css"),
    "a script": pw.request("GET", "/static/app.js"),
    "the icon": pw.request("GET", "/favicon.ico", headers=basic),
    "JSON": pw.request("GET", "/api/cron_preview?expr=0+4+*+*+*",
                       headers=basic),
    "a redirect after a POST": pw.post_form(
        "/api/ui_mode", {"mode": "simple"},
        headers=dict(basic, Referer="http://x/connections")),
    "the sign-in": login,
    "the way to the login page": pw.request(
        "GET", "/", headers={"Accept": "text/html"}),
    "the 401 for a script": pw.request("GET", "/connections"),
    "the 403 for another site": pw.post_form(
        "/api/ui_mode", {"mode": "simple"},
        headers=dict(basic, Origin="http://evil.example")),
    "the 404": pw.request("GET", "/nosuch", headers=basic),
    "the 405 for a GET that only a POST serves": None,
    "the 413": pw.request("POST", "/login", length=17 * 1024),
    "an answer written by send_error": pw.request(
        "GET", "/metrics", headers={"Authorization": "Bearer nope"}),
}
# No check starts here, on any tree: a thread would only run into the
# stand-ins.
_start = threading.Thread.start
threading.Thread.start = lambda self: None
try:
    answers["the 405 for a GET that only a POST serves"] = pw.request(
        "GET", "/api/check", headers=basic)
finally:
    threading.Thread.start = _start
paused = w.Instance(w.real_config(password="pw"))
for _ in range(5):
    paused.login("admin", "wrong", addr="10.9.9.9")
answers["the 429 while sign-in pauses"] = paused.request(
    "GET", "/login", addr="10.9.9.9")
fresh = w.Instance(w.real_config(saved_once=False))
answers["the setup wizard"] = fresh.request("GET", "/setup")

for label, resp in answers.items():
    checks[f"{label} ({resp.status}) carries each header exactly once"] = (
        carries_all(resp))

checks["…and the sample covers what it says (401, 403, 404, 405, 413, "
       "429 and a send_error 401)"] = (
    [answers[k].status for k in (
        "the 401 for a script", "the 403 for another site", "the 404",
        "the 405 for a GET that only a POST serves", "the 413",
        "the 429 while sign-in pauses",
        "an answer written by send_error")]
    == [401, 403, 404, 405, 413, 429, 401])

# ── what they say ────────────────────────────────────────────────────
page = answers["a page"]
csp = (sent(page, "Content-Security-Policy") or [""])[0]
rules = {}
for part in csp.split(";"):
    bits = part.split()
    if bits:
        rules[bits[0]] = bits[1:]
checks["the policy keeps the page out of every frame"] = (
    rules.get("frame-ancestors") == ["'none'"]
    and sent(page, "X-Frame-Options") == ["DENY"])
checks["…loads everything only from the Web UI itself"] = (
    rules.get("default-src") == ["'self'"])
checks["…scripts from itself and its own inline code, nothing else"] = (
    rules.get("script-src") == ["'self'", "'unsafe-inline'"])
checks["…styles the same way"] = (
    rules.get("style-src") == ["'self'", "'unsafe-inline'"])
checks["…images from itself or data: (the logo is one)"] = (
    rules.get("img-src") == ["'self'", "data:"])
checks["…no plugins, no <base>, forms post only back to it"] = (
    rules.get("object-src") == ["'none'"]
    and rules.get("base-uri") == ["'none'"]
    and rules.get("form-action") == ["'self'"])
checks["…and names no other source at all"] = (
    bool(rules) and not any(
        v not in ("'self'", "'none'", "'unsafe-inline'", "data:")
        for vals in rules.values() for v in vals))
checks["a script, a stylesheet or JSON is never sniffed as something else"] = (
    all(sent(answers[k], "X-Content-Type-Options") == ["nosniff"]
        for k in ("a script", "a stylesheet", "JSON", "a page")))
checks["the Referer stays on requests to the Web UI itself (the CSRF "
       "check falls back to it), and no other site gets it"] = (
    sent(page, "Referrer-Policy") == ["same-origin"])
checks["every answer sends the same four values"] = carries_all(page) and len({
    tuple(tuple(sent(r, n)) for n in NAMES)
    for r in answers.values()}) == 1

# ── the pages fit the policy ─────────────────────────────────────────
pages = {k: answers[k].text for k in ("the login page", "a page",
                                      "the setup wizard")}
sources = []
for label, html in pages.items():
    for tag, attr in (("script", "src"), ("link", "href"),
                      ("img", "src"), ("form", "action"),
                      ("iframe", "src")):
        for m in re.finditer(rf"<{tag}\b[^>]*\b{attr}=\"([^\"]*)\"", html):
            sources.append((label, tag, m.group(1)))
checks["the pages load scripts, styles, icons and images and post forms "
       f"only to themselves ({len(sources)} found)"] = (
    len(sources) > 10 and all(
        src.startswith("/") and not src.startswith("//")
        or (tag == "img" and src.startswith("data:"))
        for _l, tag, src in sources))
checks["…and none of them frames anything"] = (
    not any(tag == "iframe" for _l, tag, _s in sources))
js = ""
for name in ("app.js", "v2.js"):
    with open(os.path.join(APP, "static", name), encoding="utf-8") as f:
        js += f.read()
targets = re.findall(r"\b(?:fetch|post)\(\s*['\"]([^'\"]*)['\"]", js)
checks[f"the scripts fetch only the Web UI's own paths ({len(targets)})"] = (
    len(targets) > 5 and all(t.startswith("/") and not t.startswith("//")
                             for t in targets))

# ── through a real socket ────────────────────────────────────────────
cfg = w.real_config(password="pw")
cls = web_ui.create_handler(
    cfg, checker=None, bot=types.SimpleNamespace(t=None, enabled=False),
    store=None, restart_discord=lambda *a, **k: (True, "", ""))
srv = web_ui._QuietHTTPServer(("127.0.0.1", 0), cls)
srv.sessions = webauth.SessionStore(idle_seconds=3600, max_seconds=86400)
srv.audit, srv.token_seen, srv.debug = None, {}, False
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
live = {}
try:
    for label, path, hdrs in (
            ("the login page", "/login", {}),
            ("a send_error answer", "/metrics",
             {"Authorization": "Bearer nope"})):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request("GET", path, headers=dict(hdrs, Host=f"127.0.0.1:{port}"))
        r = c.getresponse()
        r.read()
        live[label] = (r.status, {n: r.msg.get_all(n) or [] for n in NAMES})
        c.close()
finally:
    srv.shutdown()
    srv.server_close()
for label, (status, got) in live.items():
    checks[f"over a real socket, {label} ({status}) carries all four, "
           "once each"] = (status in (200, 401)
                           and all(len(v) == 1 for v in got.values()))

sys.exit(w.report(checks))
