#!/usr/bin/env python3
"""A password or a username with an umlaut signs in like any other.

`hmac.compare_digest` refuses two `str` values as soon as either has a
character outside ASCII: it raises TypeError instead of answering. A
plaintext `WEB_PASSWORD="Pässwort"` could therefore never sign in, a
`WEB_USERNAME="jörg"` neither, and any guess with an umlaut ended the
request without an answer. Measured on 1dacd8a: `webauth.verify(
"pässwort", "secret")` and `username_matches("jörg", "admin")` raise,
the right password on the form and on Basic Auth gets no response, and
so does `/metrics?token=ä`.

What holds now, on the real handler (`webprobe.Instance`):

  * password and username are compared as UTF-8 bytes; a non-ASCII
    one signs in when it is right and is refused (401) when it is not,
    on the form and on Basic Auth alike;
  * the same for the current password in Settings and for the export
    with secrets, which ask `webauth.verify` too;
  * an API token with a non-ASCII character is refused, not a crash,
    and a right one gets in, in the query and in the Bearer header
    (which the server reads as latin-1, so the handler undoes that);
  * nothing a client can send makes the comparison raise — not even a
    lone surrogate, which no encoding accepts as it is.
  * Basic Auth credentials that are not UTF-8 are read as latin-1, so
    an umlaut password a client sends that way gets in and counts no
    failure; the 401 asks for UTF-8 with `charset="UTF-8"`, and the
    audit log names such a user as sent.
"""

import http.client
import io
import os
import sys
import threading
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import webprobe as w  # noqa: E402
import web_ui  # noqa: E402
import webauth  # noqa: E402
from container_store import ContainerStore  # noqa: E402

web_ui.FAILED_SIGNIN_DELAY = 0.0

checks = {}


def calm(fn, *a):
    """`fn(*a)`, or the name of what it raised."""
    try:
        return fn(*a)
    except Exception as e:                                  # noqa: BLE001
        return f"raised {type(e).__name__}"


# ── the comparisons themselves ───────────────────────────────────────
checks["a wrong non-ASCII guess against a plaintext password is False"] = (
    calm(webauth.verify, "pässwort", "secret") is False)
checks["a plaintext non-ASCII password verifies against itself"] = (
    calm(webauth.verify, "Pässwort", "Pässwort") is True)
checks["…and not against the same word without the umlaut"] = (
    calm(webauth.verify, "Passwort", "Pässwort") is False)
checks["a hashed non-ASCII password verifies too"] = (
    calm(webauth.verify, "Pässwort", webauth.hash_password("Pässwort"))
    is True)
checks["a lone surrogate is a wrong password, not an error"] = all(
    calm(webauth.verify, odd, stored) is False
    for odd in ("\ud800", "\udcff", "a\udce4b")
    for stored in ("secret", "Pässwort",
                   webauth.hash_password("secret")))
checks["a non-ASCII username matches itself"] = (
    calm(webauth.username_matches, "jörg", "jörg") is True
    and calm(webauth.username_matches, " jörg ", "jörg") is True)
checks["…and nothing else"] = (
    calm(webauth.username_matches, "jörg", "admin") is False
    and calm(webauth.username_matches, "jorg", "jörg") is False
    and calm(webauth.username_matches, "\ud800", "jörg") is False)

# ── the form and Basic Auth with WEB_PASSWORD=Pässwort ───────────────
PW = "Pässwort"
inst = w.Instance(w.real_config(password=PW))
r = inst.login("admin", PW, addr="10.2.0.1")
checks["the right non-ASCII password signs in on the form (302)"] = (
    r.status == 302 and bool(inst.cookie_of(r)))
if r.status != 302:
    print(f"      → {r!r}")
r = inst.login("admin", "Pässwört", addr="10.2.0.2")
checks["…a wrong one is refused (401)"] = r.status == 401
r = inst.basic_get("admin", PW, addr="10.2.0.3")
checks["…on Basic Auth the right one gets in (200)"] = r.status == 200
r = inst.basic_get("admin", "Pässwört", addr="10.2.0.4")
checks["…and a wrong one is refused (401)"] = r.status == 401
plain = w.Instance(w.real_config(password="hunter2"))
r = plain.login("admin", "hünter2", addr="10.2.0.5")
checks["a non-ASCII guess at an ASCII password is refused (401)"] = (
    r.status == 401)
r = plain.basic_get("admin", "hünter2", addr="10.2.0.6")
checks["…on Basic Auth too"] = r.status == 401

# ── WEB_USERNAME=jörg ────────────────────────────────────────────────
named = w.Instance(w.real_config(password="hunter2", username="jörg"))
r = named.login("jörg", "hunter2", addr="10.2.1.1")
checks["a non-ASCII username signs in on the form (302)"] = (
    r.status == 302)
r = named.login("jorg", "hunter2", addr="10.2.1.2")
checks["…a different name is refused (401)"] = r.status == 401
r = named.basic_get("jörg", "hunter2", addr="10.2.1.3")
checks["…on Basic Auth the name gets in (200)"] = r.status == 200
r = named.basic_get("jorg", "hunter2", addr="10.2.1.4")
checks["…and a different one does not (401)"] = r.status == 401

# ── the current password in Settings, the export with secrets ───────
setting = w.Instance(w.real_config(password=PW))
AUTH = w.basic("admin", PW)
r = setting.post_form("/settings", {"settings_page": "1",
                                    "web_password": "new-one",
                                    "web_password_current": PW},
                      headers=AUTH, addr="10.2.2.1")
checks["Settings: the right non-ASCII current password changes it"] = (
    r.status in (302, 303) and "error=" not in r.headers.get("location", "")
    and calm(webauth.verify, "new-one", setting.cfg.web_password) is True)
if calm(webauth.verify, "new-one", setting.cfg.web_password) is not True:
    print(f"      → {r!r}")
setting = w.Instance(w.real_config(password="hunter2"))
r = setting.post_form("/settings", {"settings_page": "1",
                                    "web_password": "new-one",
                                    "web_password_current": "hünter2"},
                      headers=w.basic("admin", "hunter2"), addr="10.2.2.2")
checks["…a wrong non-ASCII one is refused and changes nothing"] = (
    r.status in (302, 303) and "error=" in r.headers.get("location", "")
    and calm(webauth.verify, "hunter2", setting.cfg.web_password) is True)
# The export reads the store, so this one has a real ContainerStore.
_cfg = w.real_config(password=PW)
export = w.Instance(_cfg)
export.cls = web_ui.create_handler(
    _cfg, checker=None, bot=types.SimpleNamespace(t=None, enabled=False),
    store=ContainerStore(_cfg),
    restart_discord=lambda *_a, **_k: (True, "", ""))
export.guard = export.cls.signin_guard
export.guard._now = lambda: export.clock[0]
r = export.post_form("/api/backup_export",
                     {"confirm": "on", "web_password_current": PW},
                     headers=AUTH, addr="10.2.2.3")
checks["the export with secrets takes the right non-ASCII password"] = (
    r.status == 200
    and "attachment" in r.headers.get("content-disposition", ""))
r = export.post_form("/api/backup_export",
                     {"confirm": "on", "web_password_current": "Pässwört"},
                     headers=AUTH, addr="10.2.2.4")
checks["…and refuses a wrong one"] = (
    r.status == 303 and "error=" in r.headers.get("location", ""))

# ── an API token ─────────────────────────────────────────────────────
cfg = w.real_config(password="hunter2")
cfg.api_tokens = ["grafana:abc123"]
tok = w.Instance(cfg)
r = tok.request("GET", "/metrics?token=%C3%A4", addr="10.2.3.1")
checks["an API token with an umlaut in the query is refused (401)"] = (
    r.status == 401)
r = tok.request("GET", "/metrics", headers={"Authorization": "Bearer ä"},
                addr="10.2.3.2")
checks["…in the Bearer header too"] = r.status == 401
r = tok.request("GET", "/metrics?token=abc123", addr="10.2.3.3")
checks["…and the right token still gets in (200)"] = r.status == 200

# A right token with an umlaut. http.server reads header values as
# latin-1, so the UTF-8 bytes of "ä" reach the handler as "Ã¤"; webprobe
# takes headers as str and would skip that step, so the header goes
# through http.client.parse_headers here, the way the server reads it.
cfg = w.real_config(password="hunter2")
cfg.api_tokens = ["grafana:täst"]
uml = w.Instance(cfg)
wire = http.client.parse_headers(
    io.BytesIO("Authorization: Bearer täst\r\n\r\n".encode("utf-8")))
r = uml.request("GET", "/metrics",
                headers={"Authorization": wire["Authorization"]},
                addr="10.2.3.4")
checks["a right umlaut token in the Bearer header, as the server reads "
       "it off the wire, gets in (200)"] = r.status == 200
r = uml.request("GET", "/metrics?token=t%C3%A4st", addr="10.2.3.5")
checks["…and in the query (200)"] = r.status == 200
wire = http.client.parse_headers(
    io.BytesIO("Authorization: Bearer tast\r\n\r\n".encode("utf-8")))
r = uml.request("GET", "/metrics",
                headers={"Authorization": wire["Authorization"]},
                addr="10.2.3.6")
checks["…a wrong one in the header is still refused (401)"] = (
    r.status == 401)
# A header value that is not UTF-8 (latin-1 "ä" as one byte) stays as
# the server read it, as it always did: here that is the right token.
wire = http.client.parse_headers(
    io.BytesIO(b"Authorization: Bearer t\xe4st\r\n\r\n"))
r = uml.request("GET", "/metrics",
                headers={"Authorization": wire["Authorization"]},
                addr="10.2.3.7")
checks["…a header that is not UTF-8 is read as latin-1, as before (200)"] = (
    r.status == 200)
wire = http.client.parse_headers(
    io.BytesIO(b"Authorization: Bearer t\xe4\xe4st\r\n\r\n"))
r = uml.request("GET", "/metrics",
                headers={"Authorization": wire["Authorization"]},
                addr="10.2.3.8")
checks["…and a wrong one of those is refused, not a crash (401)"] = (
    r.status == 401)

# The same through a real socket, so the server's own header parsing is
# in the path and not my stand-in for it. http.client would send a str
# header as latin-1, so the value goes out as UTF-8 bytes, as curl does.
cls = web_ui.create_handler(
    cfg, checker=None, bot=types.SimpleNamespace(t=None, enabled=False),
    store=None, restart_discord=lambda *a, **k: (True, "", ""))
srv = web_ui._QuietHTTPServer(("127.0.0.1", 0), cls)
srv.sessions = webauth.SessionStore(idle_seconds=3600, max_seconds=86400)
srv.audit, srv.token_seen, srv.debug = None, {}, False
raised = []
# What a request thread raises is kept, not printed: a traceback in the
# output would make this file look crashed rather than red.
srv.handle_error = lambda *_a: raised.append(sys.exc_info()[0].__name__)
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
live = {}
try:
    for label, value in (("right", "Bearer täst".encode("utf-8")),
                         ("wrong", "Bearer tüst".encode("utf-8"))):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            c.request("GET", "/metrics",
                      headers={"Host": f"127.0.0.1:{port}",
                               "Authorization": value})
            resp = c.getresponse()
            resp.read()
            live[label] = resp.status
        except Exception as e:
            # A handler that raises closes the connection without an
            # answer: that is a red check here, not a crash of the file.
            live[label] = type(e).__name__
        finally:
            c.close()
finally:
    srv.shutdown()
    srv.server_close()
checks["over a real socket, the right umlaut token as UTF-8 in the Bearer "
       f"header gets in ({live.get('right')})"] = live.get("right") == 200
checks["…and a wrong umlaut token over the socket is refused "
       f"({live.get('wrong')})"] = live.get("wrong") == 401
checks[f"…and no request thread raised ({', '.join(raised) or 'none'})"] = (
    not raised)


# ── Basic Auth credentials that are not UTF-8 ────────────────────────
# RFC 7617 leaves the encoding of user:password open unless the server
# asks for UTF-8 with `charset="UTF-8"`; a client may send latin-1.
# Measured on 12f15d3: the right Pässwort as latin-1 got 401 and
# counted as a failure. Bytes that are not UTF-8 are read as latin-1
# now, as the Bearer header already is.
import base64  # noqa: E402


def basic_as(text, encoding):
    raw = base64.b64encode(text.encode(encoding)).decode("ascii")
    return {"Authorization": f"Basic {raw}"}


lat = w.Instance(w.real_config(password=PW))
r = lat.request("GET", "/favicon.ico", addr="10.2.4.1",
                headers=basic_as(f"admin:{PW}", "latin-1"))
seen = lat.guard._seen.get("10.2.4.1")
checks["the right non-ASCII password sent as latin-1 on Basic Auth gets "
       f"in ({r.status})"] = r.status == 200
checks["…and counts no failure toward the pause "
       f"({seen[0] if seen else 0})"] = not seen or seen[0] == 0
r = lat.request("GET", "/favicon.ico", addr="10.2.4.2",
                headers=basic_as("admin:Pässwört", "latin-1"))
seen = lat.guard._seen.get("10.2.4.2")
checks["…a wrong one as latin-1 is refused (401) and counted once"] = (
    r.status == 401 and bool(seen) and seen[0] == 1)
r = named.request("GET", "/favicon.ico", addr="10.2.4.3",
                  headers=basic_as("jörg:hunter2", "latin-1"))
checks["…a non-ASCII username as latin-1 gets in too "
       f"({r.status})"] = r.status == 200
r = lat.request("GET", "/favicon.ico", addr="10.2.4.4")
checks["the 401 asks for UTF-8 (charset=\"UTF-8\", RFC 7617): "
       f"{r.headers.get('www-authenticate')!r}"] = (
    r.headers.get("www-authenticate")
    == 'Basic realm="Docksentry", charset="UTF-8"')


def actor_for(inst, headers):
    """What the audit log would name for a request with `headers`."""
    h = inst.cls.__new__(inst.cls)
    h.path, h.command = "/api/pin", "POST"
    h.headers = dict({"Host": "x"}, **headers)
    h.client_address = ("10.2.4.9", 50000)
    h.server = inst.server
    return calm(h._audit_actor)


checks["the audit log names a latin-1 Basic Auth user as sent: "
       f"{actor_for(named, basic_as('jörg:hunter2', 'latin-1'))!r}"] = (
    actor_for(named, basic_as("jörg:hunter2", "latin-1"))
    == ("jörg", "web"))
checks["…and a UTF-8 one the same way"] = (
    actor_for(named, basic_as("jörg:hunter2", "utf-8")) == ("jörg", "web"))

sys.exit(w.report(checks))
