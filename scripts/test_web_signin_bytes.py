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
  * an API token with a non-ASCII character is refused, not a crash;
  * nothing a client can send makes the comparison raise — not even a
    lone surrogate, which no encoding accepts as it is.
"""

import os
import sys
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

sys.exit(w.report(checks))
