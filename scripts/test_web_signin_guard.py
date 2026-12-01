#!/usr/bin/env python3
"""Failed sign-ins earn a pause, on the login form and on Basic Auth alike.

What holds, per client address (an IPv6 address counts by its /64,
since one machine gets a whole one):

  * five failures in a row are free; the fifth starts a pause of 60 s;
  * the pause ends on its own: tries during it neither count nor
    lengthen it, and once it is over the count starts again — five
    more are free, and the pause the fifth of them starts is twice the
    one before, up to 15 minutes. So a script that keeps sending an old
    password from the same address (a dashboard widget behind the same
    proxy) cannot keep the owner out for good: after every pause the
    right password gets its turn;
  * a malformed Basic Auth header is a failure like a wrong password,
    and leaves no try reserved;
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
    not as "web";
  * a try in flight counts: a burst of requests at once on the threaded
    server gets the five free checks and no more, with four failures
    behind it one — while a burst of right passwords all get in, one
    at a time near the limit rather than refused;
  * a paused address is told so on the login page itself (429).

Driven through `webprobe.Instance`: the real handler, a real Config, one
handler class for many requests, the pause's clock stood in.
"""

import collections
import contextlib
import http.client
import io
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import webprobe as w  # noqa: E402
import webauth  # noqa: E402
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
r = inst.request("GET", "/login", addr=A)
checks["the login page says so already, before the next try (429)"] = (
    r.status == 429 and says(r, PAUSED)
    and r.headers.get("retry-after") == "60" and 'name="password"' in r.text)
r = inst.request("GET", "/login", headers=w.basic("admin", "hunter2"),
                 addr=A)
checks["…also when the browser sends Basic Auth with it"] = (
    r.status == 429 and says(r, PAUSED))
r = inst.request("GET", "/login", addr="10.0.0.6")
checks["…and another address gets the plain form (200)"] = (
    r.status == 200 and not says(r, PAUSED))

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

# ── after a pause the count starts again; the next pause is longer ───
D = "10.0.0.9"
fail_login(inst, 5, D)
inst.clock[0] += 61
after = fail_login(inst, 1, D)
r = inst.login("admin", "hunter2", addr=D)
checks["after a pause a failure is free again, and the right password "
       "then gets in"] = after == [401] and r.status == 302
if r.status != 302:
    print(f"      → after the pause: {after}, then {r.status} "
          f"Retry-After {r.headers.get('retry-after')}")
D2 = "10.0.0.16"
fail_login(inst, 5, D2)
inst.clock[0] += 61
after = fail_login(inst, 5, D2)
r = inst.login("admin", "hunter2", addr=D2)
checks["…four failures free, and the fifth starts a pause twice as long "
       "(120 s)"] = (after == [401] * 5 and r.status == 429
                     and r.headers.get("retry-after") == "120")
if after != [401] * 5:
    print(f"      → the round after the pause: {after}")
E = "10.0.0.10"
waits = []
for _ in range(8):
    fail_login(inst, 5, E)
    r = inst.login("admin", "hunter2", addr=E)
    waits.append(int(r.headers.get("retry-after") or 0))
    inst.clock[0] += waits[-1] + 1
checks["…each pause twice the one before, up to 15 minutes, no longer"] = (
    waits == [60, 120, 240, 480, 900, 900, 900, 900])
if waits != [60, 120, 240, 480, 900, 900, 900, 900]:
    print(f"      → pauses: {waits}")
inst.clock[0] += 3601
fail_login(inst, 5, E)
r = inst.login("admin", "hunter2", addr=E)
checks["…and an hour without a failure starts again at a minute"] = (
    r.status == 429 and r.headers.get("retry-after") == "60")

# ── a pause ends on its own, also with a client that keeps failing ───
# A dashboard widget still sending the old password every 30 s, from
# the address the owner's browser shares with it (bridge gateway, a
# reverse proxy, rootless Podman). From minute 10 the owner signs in
# on the form once a minute, 30 s after the widget. Measured on
# 1dacd8a: 0 of 110 sign-ins got in — after each pause exactly one try
# opened, the widget took it and doubled the pause.
#
# A request that takes longer than two real seconds ends the run: it
# sat out the guard's patience, which means a try was left reserved,
# and 300 more of those would take the better part of an hour.


def quick(send):
    """`send()`'s status, or "stuck" if it waited out the patience."""
    t = time.monotonic()
    st = send().status
    return st if time.monotonic() - t < 2 else "stuck"


own = w.Instance(w.real_config(password="hunter2"))
K = "172.18.0.1"
t0 = own.clock[0]
owner = []
for s in range(0, 120 * 60, 30):
    own.clock[0] = t0 + s
    if quick(lambda: own.basic_get("admin", "old-password",
                                   addr=K)) == "stuck":
        owner.append((s, "stuck"))
        break
    if s >= 600 and s % 60 == 30:
        owner.append((s, quick(lambda: own.login("admin", "hunter2",
                                                  addr=K))))
        if owner[-1][1] == "stuck":
            break
# Measured with this fix: the owner's first three tries fall into the
# third pause (240 s, minutes 9–13), the fourth gets in, and from then on
# the widget never gets five failures in a row again — each sign-in of
# the owner forgets them.
statuses = [st for _s, st in owner]
checks["a widget failing every 30 s does not lock the owner out: "
       "refused only until the pause running then is over"] = (
    len(statuses) == 110 and statuses[:3] == [429] * 3
    and statuses[3] == 302)
checks["…and in on every try after that"] = (
    statuses[3:] == [302] * 107)
if statuses[3:] != [302] * 107 or statuses[:3] != [429] * 3:
    print(f"      → owner: {statuses}")
own = w.Instance(w.real_config(password="hunter2"))
K = "10.0.2.100"
owner = []
for m in range(60):
    own.clock[0] = t0 + m * 60
    if quick(lambda: own.basic_get("admin", "old-password",
                                   addr=K)) == "stuck":
        owner.append("stuck")
        break
    if m >= 20:
        own.clock[0] += 30
        owner.append(quick(lambda: own.login("admin", "hunter2", addr=K)))
        if owner[-1] == "stuck":
            break
checks["…nor one failing once a minute: every try of the owner gets "
       "in"] = owner == [302] * 40
if owner != [302] * 40:
    print(f"      → owner once a minute: {owner}")

# A try decided while a pause runs — it was reserved before the pause
# started — is not a failure on top: it neither counts nor lengthens it.
g = webauth.SignInGuard()
_t = [0.0]
g._now = lambda: _t[0]
for _ in range(5):
    g.begin("k")
    g.failed("k")
before = g.wait("k")
late = g.failed("k")
checks["a failure decided during a pause neither counts nor lengthens "
       "it"] = before == 60 and late == 0 and g.wait("k") == 60
_t[0] = 61
checks["…and after it the first failure is free again"] = (
    g.begin("k") == 0 and g.failed("k") == 0 and g.wait("k") == 0)

# One try at a time is open with four failures behind it. A second
# request that waits longer than its patience is answered like a
# one-second pause — never with a try of its own beside the one in
# flight (F6, A66: nothing held this).
g2 = webauth.SignInGuard()
g2._now = lambda: 0.0
for _ in range(4):
    g2.begin("a")
    g2.failed("a")
first = g2.begin("a")
second = g2.begin("a", patience=0.2)
checks["with four failures behind it, a second try while the first is "
       "undecided waits and is then answered like a pause, not let in"] = (
    first == 0 and second == 1 and g2._busy.get("a") == 1)

# ── a malformed Basic Auth header ────────────────────────────────────
# It counts like a wrong password, and its reserved try is decided. A
# try left reserved would hold every later request from the address —
# the right password too — until the patience runs out.
M = "10.0.0.40"
bad = {"Authorization": "Basic !!!"}
r = inst.request("GET", "/favicon.ico", headers=bad, addr=M)
checks["a malformed Basic Auth header is refused (401) and leaves no "
       "try reserved"] = (
    r.status == 401 and not getattr(inst.guard, "_busy", {}).get(M))
for _ in range(4):
    inst.request("GET", "/favicon.ico", headers=bad, addr=M)
t1 = time.monotonic()
r = inst.basic_get("admin", "hunter2", addr=M)
checks["…five of them are five failures: the address waits the first "
       "pause (Retry-After 60)"] = (
    r.status == 429 and r.headers.get("retry-after") == "60"
    and time.monotonic() - t1 < 2)
if r.headers.get("retry-after") != "60":
    print(f"      → after five malformed headers: {r!r}")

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

# ── at once: a try in flight counts ──────────────────────────────────
# The threaded server the container runs, on a real socket. Each check
# of a password is held open 50 ms longer — the real check still
# decides — so that a burst is sure to overlap: checking the pause,
# then the password, then counting would let all of them through.
_verify = webauth.verify
_checked = [0]
_lock = threading.Lock()


def _slow_verify(password, stored):
    with _lock:
        _checked[0] += 1
    ok = _verify(password, stored)
    time.sleep(0.05)
    return ok


class _Server(web_ui._QuietHTTPServer):
    # The listen backlog only, so that 20 connections at once all land
    # without a SYN retry; the handling is the container's.
    request_queue_size = 64


def burst(inst, n, pw, on_form=False):
    """`n` requests at once from 127.0.0.1, Basic Auth or the form.
    Returns ({status: count}, passwords checked, Retry-After seen)."""
    srv = _Server(("127.0.0.1", 0), inst.cls)
    srv.sessions = inst.server.sessions
    srv.audit = inst.audit
    srv.token_seen = {}
    srv.debug = False
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    gate = threading.Barrier(n)
    got, retry = collections.Counter(), collections.Counter()

    def one(i):
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
            c.connect()
            hdrs = {"Host": "x"}
            body = None
            if on_form:
                from urllib.parse import urlencode
                body = urlencode({"username": "admin", "password": pw,
                                  "next": "/"})
                hdrs.update({"Origin": "http://x", "Content-Type":
                             "application/x-www-form-urlencoded"})
            else:
                hdrs.update(w.basic("admin", pw))
            gate.wait()
            if on_form:
                c.request("POST", "/login", body=body, headers=hdrs)
            else:
                c.request("GET", "/favicon.ico", headers=hdrs)
            r = c.getresponse()
            r.read()
            with _lock:
                got[r.status] += 1
                if r.getheader("Retry-After"):
                    retry[r.getheader("Retry-After")] += 1
        except Exception as e:                              # noqa: BLE001
            with _lock:
                got[f"{type(e).__name__}"] += 1

    _checked[0] = 0
    webauth.verify = _slow_verify
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            ts = [threading.Thread(target=one, args=(i,)) for i in range(n)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
    finally:
        webauth.verify = _verify
        srv.shutdown()
        srv.server_close()
    return dict(got), _checked[0], dict(retry)


N = 20
fast = w.Instance(w.real_config(password="hunter2"))
got, checked, _r = burst(fast, N, "wrong")
checks["20 wrong Basic Auth requests at once: five passwords checked"] = (
    checked == 5 and got == {401: 5, 429: N - 5})
if got != {401: 5, 429: N - 5} or checked != 5:
    print(f"      → Basic burst: {got}, {checked} checked")
fast.clock[0] += 61
got, checked, retry = burst(fast, N, "wrong")
checks["…the burst after the pause gets five again, and the next pause "
       "is twice as long"] = (
    checked == 5 and got == {401: 5, 429: N - 5}
    and retry == {"120": N - 5})
if got != {401: 5, 429: N - 5} or checked != 5:
    print(f"      → burst after the pause: {got}, {checked} checked, "
          f"Retry-After {retry}")
four = w.Instance(w.real_config(password="hunter2"))
fail_basic(four, 4, "127.0.0.1")
got, checked, retry = burst(four, N, "wrong")
checks["…and a burst with four failures behind it gets one"] = (
    checked == 1 and got == {401: 1, 429: N - 1}
    and retry == {"60": N - 1})
if got != {401: 1, 429: N - 1} or checked != 1:
    print(f"      → burst after four failures: {got}, {checked} checked, "
          f"Retry-After {retry}")
form = w.Instance(w.real_config(password="hunter2"))
got, checked, _r = burst(form, N, "wrong", on_form=True)
checks["20 wrong form sign-ins at once: five passwords checked"] = (
    checked == 5 and got == {401: 5, 429: N - 5})
if got != {401: 5, 429: N - 5} or checked != 5:
    print(f"      → form burst: {got}, {checked} checked")
right = w.Instance(w.real_config(password="hunter2"))
got, checked, _r = burst(right, N, "hunter2")
checks["20 right Basic Auth requests at once all get in"] = (
    got == {200: N} and checked == N)
if got != {200: N}:
    print(f"      → right burst: {got}")
fail_basic(right, 4, "127.0.0.1")
got, checked, _r = burst(right, N, "hunter2")
checks["…also with four failures before them: one at a time, none "
       "refused"] = got == {200: N} and checked == N
if got != {200: N}:
    print(f"      → right burst: {got}")

# ── a check that raises hands its try back ───────────────────────────
# Until 3.0 a non-ASCII guess made hmac.compare_digest raise; that is
# fixed (test_web_signin_bytes), so a stand-in check raises here.
# Whatever the request answers, the try must not stay reserved, or the
# address is held for good.
odd = w.Instance(w.real_config(password="hunter2"))
J = "10.0.0.30"


def _raising_verify(password, stored):
    if password == "raise":
        raise RuntimeError("a check that raises")
    return _verify(password, stored)


webauth.verify = _raising_verify
try:
    raised = [odd.login("admin", "raise", addr=J).status
              for _ in range(6)]
    raised += [odd.basic_get("admin", "raise", addr=J).status
               for _ in range(6)]
finally:
    webauth.verify = _verify
t0 = time.monotonic()
r = odd.login("admin", "hunter2", addr=J)
checks["a check that raises leaves no try reserved"] = (
    r.status == 302 and time.monotonic() - t0 < 2
    and not getattr(odd.guard, "_busy", {}))
if r.status != 302:
    print(f"      → after raising checks {raised}: {r!r}")

sys.exit(w.report(checks))
