#!/usr/bin/env python3
"""Failed sign-ins earn a pause, on the login form and on Basic Auth alike.

What holds, per client address (an IPv6 address counts by its /64,
since one machine gets a whole one):

  * five failures in a row are free; the fifth starts a pause of 60 s,
    and every failure after a pause doubles it, up to 15 minutes;
  * during the pause no password is tried at all — the right one is
    refused like any other (429, with Retry-After), because a pause
    that lets the right guess through still answers the guess;
  * a request with a live session is never paused, so somebody already
    signed in keeps working while a script outside is being held off;
  * a successful sign-in on the form forgets the address's failures,
    and an hour without a failure forgets them too. A right Basic Auth
    request does not: that is every request a script makes, and behind
    a reverse proxy it would wipe the count for everyone;
  * a wrong Basic Auth password is slowed by the same delay as the form;
  * the start of each pause is one line in the log and one audit entry,
    with the address; a failed form sign-in carries the address too;
  * an action through a session is audited under the session's name,
    not as "web".

Driven through `webprobe.Instance`: the real handler, a real Config, one
handler class for many requests, the pause's clock stood in.
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import webprobe as w  # noqa: E402
import web_ui  # noqa: E402

EN, DE = w.lang("en"), w.lang("de")
PAUSED = EN.get("web_login_paused", "\0missing paused text")
PAUSED_DE = DE.get("web_login_paused", "\0missing paused text de")

# Fast for every check that does not measure the delay itself. A tree
# without the name ignores it and sleeps its own half second.
web_ui.FAILED_SIGNIN_DELAY = 0.0

checks = {}


def says(resp, text):
    head = text.split("{", 1)[0].strip()
    return bool(head) and web_ui._e(head) in resp.text


def fail_login(inst, n, addr):
    return [inst.login("admin", "wrong", addr=addr).status for _ in range(n)]


def fail_basic(inst, n, addr):
    return [inst.basic_get("admin", "wrong", addr=addr).status
            for _ in range(n)]


inst = w.Instance(w.real_config(password="hunter2"))
checks["the instance has a pause to keep"] = inst.guard is not None

# ── the form ─────────────────────────────────────────────────────────
A = "10.0.0.5"
first = fail_login(inst, 5, A)
checks["five wrong sign-ins are each answered 401"] = first == [401] * 5
r = inst.login("admin", "hunter2", addr=A)
checks["the sixth, with the right password, is refused (429)"] = (
    r.status == 429)
checks["…without a session cookie"] = "set-cookie" not in r.headers
checks["…saying to wait"] = says(r, PAUSED)
checks["…with Retry-After: 60"] = r.headers.get("retry-after") == "60"
if r.status != 429:
    print(f"      → sixth sign-in: {r!r}")
r = inst.basic_get("admin", "hunter2", addr=A)
checks["Basic Auth from the same address waits too (429)"] = (
    r.status == 429 and r.headers.get("retry-after") == "60")
checks["…and does not pop the browser's password box"] = (
    "www-authenticate" not in r.headers)
r = inst.login("admin", "hunter2", addr="10.0.0.6")
checks["another address signs in as usual"] = r.status == 302

inst.clock[0] += 61
r = inst.login("admin", "hunter2", addr=A)
checks["after the pause the right password gets in"] = r.status == 302

# ── a session is never paused ────────────────────────────────────────
C = "10.0.0.7"
cookie = inst.cookie_of(inst.login("admin", "hunter2", addr=C))
fail_login(inst, 6, C)
r = inst.request("GET", "/favicon.ico",
                 headers={"Cookie": f"{web_ui.SESSION_COOKIE}={cookie}"},
                 addr=C)
checks["a signed-in session keeps working while its address waits"] = (
    bool(cookie) and r.status == 200)

# ── Basic Auth counts the same way ───────────────────────────────────
H = "10.0.0.8"
checks["five wrong Basic Auth requests are each 401"] = (
    fail_basic(inst, 5, H) == [401] * 5)
r = inst.basic_get("admin", "hunter2", addr=H)
checks["…and the right one after them waits (429)"] = r.status == 429
r = inst.login("admin", "hunter2", addr=H)
checks["…on the form too: one count for both ways in"] = r.status == 429

# ── the pause grows, and has a ceiling ───────────────────────────────
D = "10.0.0.9"
fail_login(inst, 5, D)
inst.clock[0] += 61
fail_login(inst, 1, D)
r = inst.login("admin", "hunter2", addr=D)
checks["a failure right after a pause doubles it (120 s)"] = (
    r.status == 429 and r.headers.get("retry-after") == "120")
E = "10.0.0.10"
waits = []
for _ in range(12):
    fail_login(inst, 5 if not waits else 1, E)
    r = inst.login("admin", "hunter2", addr=E)
    waits.append(int(r.headers.get("retry-after") or 0))
    inst.clock[0] += waits[-1] + 1
checks["…up to 15 minutes, no longer"] = (
    max(waits, default=0) == 900 and waits[-1] == 900)
if max(waits, default=0) != 900:
    print(f"      → pauses: {waits}")

# ── tries during a pause do not count ────────────────────────────────
I = "10.0.0.11"
fail_login(inst, 5, I)
during = fail_login(inst, 10, I)
inst.clock[0] += 61
r = inst.login("admin", "hunter2", addr=I)
checks["wrong tries during a pause are refused without counting"] = (
    during == [429] * 10 and r.status == 302)

# ── forgetting ───────────────────────────────────────────────────────
F = "10.0.0.12"
fail_login(inst, 4, F)
ok = inst.login("admin", "hunter2", addr=F).status
fail_login(inst, 4, F)
r = inst.login("admin", "hunter2", addr=F)
checks["a success forgets the failures before it"] = (
    ok == 302 and r.status == 302)
F2 = "10.0.0.15"
fail_basic(inst, 4, F2)
ok = inst.basic_get("admin", "hunter2", addr=F2).status
fail_basic(inst, 1, F2)
r = inst.basic_get("admin", "hunter2", addr=F2)
checks["…a right Basic Auth request does not: it is every request of "
       "a script"] = ok == 200 and r.status == 429
G = "10.0.0.13"
fail_login(inst, 4, G)
inst.clock[0] += 3601
fail_login(inst, 4, G)
r = inst.login("admin", "hunter2", addr=G)
checks["an hour without a failure forgets them too"] = r.status == 302
G2 = "10.0.0.14"
fail_login(inst, 4, G2)
inst.clock[0] += 1800
fail_login(inst, 1, G2)
r = inst.login("admin", "hunter2", addr=G2)
checks["…but half an hour does not"] = r.status == 429

# ── IPv6 counts by its /64 ───────────────────────────────────────────
fail_login(inst, 5, "2001:db8:1:2::1")
r = inst.login("admin", "hunter2", addr="2001:db8:1:2::ffff")
checks["another address in the same IPv6 /64 waits too"] = r.status == 429
r = inst.login("admin", "hunter2", addr="2001:db8:1:3::1")
checks["…the next /64 does not"] = r.status == 302

# ── bounded ──────────────────────────────────────────────────────────
g = inst.guard
if g is not None:
    for n in range(6000):
        g.failed(f"198.51.{n // 250}.{n % 250}")
checks["the record of failures stays bounded"] = (
    g is not None and 0 < len(g) <= getattr(g, "limit", 0) <= 5000)

# ── the brake on Basic Auth ──────────────────────────────────────────
web_ui.FAILED_SIGNIN_DELAY = 0.3
t0 = time.monotonic()
r = inst.basic_get("admin", "wrong", addr="10.0.0.20")
took = time.monotonic() - t0
checks["a wrong Basic Auth password is slowed like the form"] = (
    r.status == 401 and took >= 0.25)
t0 = time.monotonic()
r = inst.basic_get("admin", "hunter2", addr="10.0.0.21")
checks["…a right one is not"] = (
    r.status == 200 and time.monotonic() - t0 < 0.25)
t0 = time.monotonic()
r = inst.request("GET", "/favicon.ico", addr="10.0.0.22")
checks["…nor a request with no credentials at all"] = (
    r.status == 401 and time.monotonic() - t0 < 0.25)
web_ui.FAILED_SIGNIN_DELAY = 0.0

# ── the trace ────────────────────────────────────────────────────────
tr = w.Instance(w.real_config(password="hunter2"))
logs = [tr.login("admin", "wrong", addr="10.1.0.1").log for _ in range(5)]
checks["the pause starting is one line in the log, with the address"] = (
    sum(1 for x in logs if x.strip()) == 1 and "10.1.0.1" in logs[-1])
paused = [e for e in tr.audit.entries if e["target"] == "paused"]
checks["…and one audit entry, with the address"] = (
    len(paused) == 1
    and paused[0]["detail"].get("from") == "10.1.0.1"
    and paused[0]["action"] == "/login")
failed = [e for e in tr.audit.entries if e["target"] == "failed"]
checks["a failed form sign-in is audited with its address"] = (
    len(failed) == 5 and all(e["detail"].get("from") == "10.1.0.1"
                             for e in failed))
blogs = [tr.basic_get("admin", "wrong", addr="10.1.0.2").log
         for _ in range(5)]
checks["Basic Auth: the same one line when its pause starts"] = (
    sum(1 for x in blogs if x.strip()) == 1 and "10.1.0.2" in blogs[-1])
checks["…and no audit entry per wrong Basic Auth request"] = (
    sum(1 for e in tr.audit.entries
        if e["detail"].get("from") == "10.1.0.2") == 1)

# ── in the configured language ───────────────────────────────────────
de = w.Instance(w.real_config(password="hunter2", language="de"))
fail_login(de, 5, A)
r = de.login("admin", "hunter2", addr=A)
checks["the pause is explained in the configured language"] = (
    r.status == 429 and PAUSED_DE != PAUSED and says(r, PAUSED_DE))

# ── who did it ───────────────────────────────────────────────────────
named = w.Instance(w.real_config(password="hunter2", username="andreas"))
cookie = named.cookie_of(named.login("andreas", "hunter2"))
r = named.post_form("/api/ui_mode", {"mode": "simple"},
                    headers={"Cookie": f"{web_ui.SESSION_COOKIE}={cookie}"})
mine = [e for e in named.audit.entries if e["action"] == "/api/ui_mode"]
checks["an action through a session is audited under its name"] = (
    bool(cookie) and len(mine) == 1 and mine[0]["actor"] == "andreas")
r = named.post_form("/api/ui_mode", {"mode": "simple"},
                    headers=w.basic("andreas", "hunter2"))
mine = [e for e in named.audit.entries if e["action"] == "/api/ui_mode"]
checks["…as one through Basic Auth already was"] = (
    len(mine) == 2 and mine[1]["actor"] == "andreas")

sys.exit(w.report(checks))
