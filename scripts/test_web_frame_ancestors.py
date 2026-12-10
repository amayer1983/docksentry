#!/usr/bin/env python3
"""WEB_FRAME_ANCESTORS: who may hold the Web UI in a frame.

What holds:

  * unset or empty: the headers are exactly what they were —
    `frame-ancestors 'none'` and `X-Frame-Options: DENY`;
  * set to `'self'` and origins: the policy names exactly those in
    `frame-ancestors`, every other directive is untouched, and
    X-Frame-Options is not sent at all (it cannot name a second
    origin, and a browser would honour it over the policy);
  * commas or spaces separate sources; a source twice counts once;
  * a value with anything else in it — a `;`, a quote, a path, `'none'`,
    a bare `*`, a second directive — is refused as a whole: the pages
    stay closed ('none', DENY) and the start log says which token;
  * the value reaches the real handler from the environment, on pages,
    the login page and a send_error answer alike.

Driven through the real handler (`webprobe`) and the real
`Config.from_env()`.
"""

import contextlib
import io
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import webprobe as w  # noqa: E402
import web_ui  # noqa: E402
import config as cfgmod  # noqa: E402

checks = {}


def sent(resp, name):
    low = name.lower()
    return [ln.partition(":")[2].strip() for ln in getattr(
        resp, "head_lines", []) if ln.partition(":")[0].strip().lower() == low]


def rules_of(resp):
    csp = (sent(resp, "Content-Security-Policy") or [""])[0]
    out = {}
    for part in csp.split(";"):
        bits = part.split()
        if bits:
            out[bits[0]] = bits[1:]
    return out


def served(value):
    """The answers of a Web UI started with WEB_FRAME_ANCESTORS=value,
    and what the start printed."""
    keep = os.environ.get("WEB_FRAME_ANCESTORS")
    if value is None:
        os.environ.pop("WEB_FRAME_ANCESTORS", None)
    else:
        os.environ["WEB_FRAME_ANCESTORS"] = value
    log = io.StringIO()
    try:
        cfg = w.real_config(password="pw")
        # real_config swallows the start's output; the line the start
        # prints comes from this function.
        with contextlib.redirect_stdout(log):
            getattr(cfgmod, "_frame_ancestors_from_env", lambda: "")()
    finally:
        if keep is None:
            os.environ.pop("WEB_FRAME_ANCESTORS", None)
        else:
            os.environ["WEB_FRAME_ANCESTORS"] = keep
    inst = w.Instance(cfg)
    return cfg, inst, log.getvalue()


def closed(resp):
    return (rules_of(resp).get("frame-ancestors") == ["'none'"]
            and sent(resp, "X-Frame-Options") == ["DENY"])


# ── unset / empty: as before ─────────────────────────────────────────
for label, val in (("unset", None), ("empty", ""), ("only blanks", "  ,  ")):
    cfg, inst, log = served(val)
    r = inst.request("GET", "/login")
    checks[f"{label}: frame-ancestors 'none' and X-Frame-Options DENY"] = (
        closed(r) and getattr(cfg, "web_frame_ancestors", None) == "" and not log.strip())

# ── set: those sources, no X-Frame-Options ───────────────────────────
cfg, inst, log = served("https://dash.lan, http://192.168.1.5:7575 'self'")
pages = {"the login page": inst.request("GET", "/login"),
         "a static file": inst.request("GET", "/static/app.css"),
         "a send_error answer": inst.request(
             "GET", "/metrics", headers={"Authorization": "Bearer nope"})}
for label, r in pages.items():
    checks[f"set: {label} names exactly those sources"] = (
        rules_of(r).get("frame-ancestors")
        == ["https://dash.lan", "http://192.168.1.5:7575", "'self'"])
    checks[f"…{label} sends no X-Frame-Options"] = (
        sent(r, "X-Frame-Options") == [])
    checks[f"…{label} keeps the other directives"] = (
        rules_of(r).get("default-src") == ["'self'"]
        and rules_of(r).get("object-src") == ["'none'"]
        and rules_of(r).get("form-action") == ["'self'"]
        and rules_of(r).get("base-uri") == ["'none'"]
        and len(sent(r, "Content-Security-Policy")) == 1)
    checks[f"…{label} still sends nosniff and the referrer policy"] = (
        sent(r, "X-Content-Type-Options") == ["nosniff"]
        and sent(r, "Referrer-Policy") == ["same-origin"])

cfg, inst, log = served("*.example.com:8443 dash.lan dash.lan")
checks["wildcard host with port, bare host, duplicate counted once"] = (
    getattr(cfg, "web_frame_ancestors", None) == "*.example.com:8443 dash.lan"
    and rules_of(inst.request("GET", "/login")).get("frame-ancestors")
    == ["*.example.com:8443", "dash.lan"])

# ── refused values: closed, and the log names the token ──────────────
for bad in ("https://a.lan; script-src *",
            "https://a.lan;script-src",
            "'none'",
            "*",
            "https://a.lan/path",
            "https://ok.lan 'unsafe-inline'",
            "https://a.lan\r\nX-Evil: 1",
            "javascript:alert(1)",
            "data:",
            "https://a.lan,'none'",
            "https://dash.lan /"):
    cfg, inst, log = served(bad)
    r = inst.request("GET", "/login")
    checks[f"refused {bad!r}: stays closed, says so"] = (
        closed(r) and getattr(cfg, "web_frame_ancestors", None) == ""
        and "WEB_FRAME_ANCESTORS" in log
        and len(sent(r, "Content-Security-Policy")) == 1
        and sent(r, "X-Evil") == [])

# ── a lone 'self' loses its quotes in the environment ───────────────
cfg, inst, log = served("'self'")
checks["a lone 'self' (quotes stripped by the environment) means 'self'"] = (
    getattr(cfg, "web_frame_ancestors", None) == "'self'"
    and rules_of(inst.request("GET", "/login")).get("frame-ancestors")
    == ["'self'"])

# ── the parser itself ────────────────────────────────────────────────
p = getattr(cfgmod, "parse_frame_ancestors", lambda raw: (None, None))
checks["parse: IPv6 literal and port wildcard"] = (
    p("http://[::1]:3000 https://h:*") == ("http://[::1]:3000 https://h:*", ""))
checks["parse: names the first bad token"] = (
    p("https://a.lan ; x") == ("", ";"))

# What gets copied from an address bar is taken: a trailing slash and
# capital letters are the same origin to the browser. A path is still no
# origin, and neither is a second slash.
checks["parse: a trailing slash is the same origin"] = (
    p("https://dash.lan/") == ("https://dash.lan", ""))
checks["parse: capitals are the same origin"] = (
    p("HTTPS://Dash.LAN:8443/") == ("https://dash.lan:8443", ""))
checks["parse: a path is still refused"] = (
    p("https://dash.lan/x")[0] == "" and p("https://dash.lan//")[0] == "")
checks["parse: a lone slash is named, not swallowed"] = (
    p("https://dash.lan /") == ("", "/") and p("/") == ("", "/"))
checks["parse: a slash after an origin is still taken"] = (
    p("HTTPS://Dash.lan/") == ("https://dash.lan", ""))
checks["parse: NONE is refused like none"] = p("NONE") == ("", "none")
checks["parse: the same origin written twice is named once"] = (
    p("https://dash.lan https://DASH.lan/") == ("https://dash.lan", ""))

sys.exit(w.report(checks))
