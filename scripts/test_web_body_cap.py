#!/usr/bin/env python3
"""No POST body is read past a fixed size, signed in or not.

`do_POST` looks at Content-Length before anything else: over 16 KB
on /login or over 1 MB anywhere else is a 413 and nothing of the body
is read; a Content-Length that is not a whole number of bytes is a 400
rather than a crash (or, for -1, a read to the end of the stream). The
backup import keeps its own, larger cap and its own translated answer.

Driven through `webprobe.Instance`; the body records every read, so
"nothing was read" is measured, not assumed.
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import webprobe as w  # noqa: E402
import web_ui  # noqa: E402

web_ui.FAILED_SIGNIN_DELAY = 0.0
EN = w.lang("en")
HUGE = 128 * 1024 * 1024
FORM = b"username=admin&password=hunter2&next=/"

checks = {}
pw = w.Instance(w.real_config(password="hunter2"))

r = pw.request("POST", "/login", body=FORM, length=HUGE)
checks["a 128 MB sign-in is refused with 413"] = r.status == 413
checks["…and not a byte of it is read"] = r.body.most_asked() == 0
checks["…and the connection is closed after it"] = (
    r.headers.get("connection", "").lower() == "close")
if r.status != 413:
    print(f"      → {r!r}, largest read {r.body.most_asked()}")
r = pw.request("POST", "/login", body=FORM, length=17 * 1024)
checks["17 KB is already too much for a sign-in"] = (
    r.status == 413 and r.body.most_asked() == 0)
r = pw.login("admin", "hunter2")
checks["an ordinary sign-in still gets in"] = r.status == 302

for bad in ("abc", "-1", "1e9"):
    r = pw.request("POST", "/login", body=FORM, headers={
        "Content-Length": bad})
    checks[f"Content-Length {bad!r} is a 400, nothing read"] = (
        r.status == 400 and r.body.most_asked() == 0)

auth = w.basic("admin", "hunter2")
r = pw.request("POST", "/api/ui_mode", headers=auth, body=b"mode=simple",
               length=HUGE)
checks["signed in: a 128 MB POST is refused with 413"] = r.status == 413
checks["…unread"] = r.body.most_asked() == 0
r = pw.request("POST", "/api/ui_mode", headers=auth,
               body=b"mode=simple", length=1024 * 1024 + 1)
checks["…and so is one byte over a megabyte"] = (
    r.status == 413 and r.body.most_asked() == 0)
body = b"mode=simple&pad=" + b"x" * (1024 * 1024 - 16)
r = pw.request("POST", "/api/ui_mode", headers=auth, body=body)
checks["exactly a megabyte still goes through"] = (
    len(body) == 1024 * 1024 and r.status == 303)
r = pw.request("POST", "/api/ui_mode", body=b"mode=simple", length=HUGE)
checks["without credentials: 413 as well, unread"] = (
    r.status == 413 and r.body.most_asked() == 0)

open_ = w.Instance(w.real_config(saved_once=False))
r = open_.request("POST", "/api/ui_mode", body=b"mode=simple", length=HUGE)
checks["an instance without a password: 413, unread"] = (
    r.status == 413 and r.body.most_asked() == 0)

# The backup import keeps its own cap and its own words.
jhdr = dict(auth, **{"Content-Type": "application/json"})
r = pw.request("POST", "/api/backup_import", headers=jhdr,
               body=b"x" * 1500000)
checks["a 1.5 MB backup import is not stopped by the general cap"] = (
    r.status != 413 and r.body.most_asked() == 1500000)
r = pw.request("POST", "/api/backup_import", headers=jhdr, body=b"{}",
               length=HUGE)
_too_big = EN["restore_too_big"].split("{", 1)[0].strip()
try:
    _said = json.loads(r.text).get("error", "")
except ValueError:
    _said = ""
checks["…and an oversized one still gets its own translated 413"] = (
    r.status == 413 and r.body.most_asked() == 0
    and bool(_too_big) and _said.startswith(_too_big))

sys.exit(w.report(checks))
