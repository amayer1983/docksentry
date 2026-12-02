#!/usr/bin/env python3
"""The gate, not the lock — and the gate was the part nobody drove.

`webauth.verify` is well covered: `test_web_login.py` goes red the
moment you make every password valid. What was not covered is the thing
that *calls* it. On 06.10.2026 a mutation sweep found `_check_auth`
could be made to return `True` unconditionally and not one of 181
procedures noticed — I reproduced it myself, with a full sweep per
mutation. Eight procedures switch it off with
`h._check_auth = lambda: True` so that the page under test can render,
which is reasonable for them and left the gate with nothing.

What it has to get right:

* **no password set means open.** That is documented behaviour, and the
  failure direction matters: a fresh install with no `WEB_PASSWORD` must
  not lock the owner out of the page where the password is set.
* **…unless the settings file was quarantined.** Then the empty password
  is not a choice, it is a loss — the file went aside and took the
  password with it, and `web_setup_done` is False again. The first
  visitor would be handed the setup wizard on an instance running as
  root on the Docker socket (audit, 07.11.2026).
* **a password set means closed** until a session cookie or correct
  Basic Auth says otherwise. Basic Auth stays because `curl -u` and
  every existing script uses it; the login form exists because a
  password manager can fill a form and never could fill the browser's
  Basic Auth dialog (#60, @NotRetarded).
* **the password is read fresh on every request**, so changing it in
  Settings takes effect without a restart — and, the half that matters
  here, so does *setting* one on an install that had none.

Driven against the real method, with real headers.
"""
import base64
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import web_ui  # noqa: E402
import webauth  # noqa: E402

checks = {}


class _Cfg:
    """A config that answers anything — including the calls.

    `__getattr__` returning `""` for everything meant
    `config.save_persistent()` raised `TypeError: 'str' object is not
    callable` the moment a request got past the gate. The procedure
    then died with a traceback and printed not one ✅ or ❌, and the
    guard ratchet read that non-zero exit as "the mutation was caught".
    Ten of seventeen checks would really have been red; none of them
    reached the output. A missing attribute must not be able to decide
    whether this file reports anything.
    """

    def __init__(self, password="", username=""):
        self.web_password = password
        self.web_username = username
        self.language = "en"

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        # Callables stay callable, so a path past the gate runs instead
        # of exploding; everything else is the empty answer it was.
        if name.startswith(("save", "load", "apply", "write", "set_")):
            return lambda *a, **kw: None
        return ""


def _handler(cfg, headers=None, session=None):
    handler_cls = web_ui.create_handler(
        cfg, checker=None, bot=types.SimpleNamespace(t=None),
        store=None, restart_discord=lambda *_a, **_k: None)
    h = handler_cls.__new__(handler_cls)
    h.path = "/"
    h.headers = headers or {}
    h.client_address = ("127.0.0.1", 0)
    h.rfile = types.SimpleNamespace(read=lambda n: b"")
    # Sessions are their own mechanism with their own tests; what this
    # file needs is to say "there is a session" or "there is not".
    h._session_user = lambda: session
    return h


def _basic(user, password):
    raw = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


HASH = webauth.hash_password("correct horse")

# ── no password set: open, on purpose ────────────────────────────────
checks["with no password set, the page is open"] = (
    _handler(_Cfg(password=""))._check_auth() is True)
checks["…which is what keeps a fresh install usable"] = (
    _handler(_Cfg(password=""), headers={})._check_auth() is True)

# ── a password set: closed until proven otherwise ────────────────────
locked = _Cfg(password=HASH)
checks["with a password set, a bare request is refused"] = (
    _handler(locked)._check_auth() is False)
checks["…and so is the wrong password"] = (
    _handler(locked, headers=_basic("", "wrong"))._check_auth() is False)
checks["…and an empty password"] = (
    _handler(locked, headers=_basic("", ""))._check_auth() is False)
# With a payload that WOULD decode, so the scheme is what is being
# tested. `Bearer something` failed at the base64 step instead, and
# replacing `startswith("Basic ")` with `if not auth:` kept this green
# while every scheme with a valid payload authenticated.
_valid_payload = base64.b64encode(b":correct horse").decode()
checks["…and a header that is not Basic at all"] = all(
    _handler(locked, headers={"Authorization": f"{scheme} {_valid_payload}"}
             )._check_auth() is False
    for scheme in ("Bearer", "Digest", "Negotiate", "basic", "BASIC"))
checks["…and Basic with rubbish behind it"] = (
    _handler(locked,
             headers={"Authorization": "Basic not-base64!!"})._check_auth()
    is False)
checks["…and Basic with no colon in it"] = (
    _handler(locked,
             headers={"Authorization": "Basic "
                      + base64.b64encode(b"nocolon").decode()})._check_auth()
    is False)

# ── …and open to the right one ───────────────────────────────────────
checks["the right password gets in"] = (
    _handler(locked, headers=_basic("", "correct horse"))._check_auth()
    is True)
checks["…and so does a valid session, with no header at all"] = (
    _handler(locked, session="admin")._check_auth() is True)

# ── the username, when one is configured ─────────────────────────────
named = _Cfg(password=HASH, username="andreas")
checks["with a username set, the right pair gets in"] = (
    _handler(named, headers=_basic("andreas", "correct horse"))._check_auth()
    is True)
checks["…and the wrong user with the right password does not"] = (
    _handler(named, headers=_basic("someone", "correct horse"))._check_auth()
    is False)

# ── a plaintext WEB_PASSWORD still works ─────────────────────────────
# It is the only thing the environment can carry, so `verify` takes both
# a hash and a plain value — and the gate must not care which it got.
plain = _Cfg(password="hunter2")
checks["a plaintext WEB_PASSWORD is honoured"] = (
    _handler(plain, headers=_basic("", "hunter2"))._check_auth() is True
    and _handler(plain, headers=_basic("", "nope"))._check_auth() is False)

# ── read fresh, every request ────────────────────────────────────────
# Not a nicety: it is what makes "set a password in Settings" take
# effect, and an install that had none is exactly the one where somebody
# is setting one for the first time.
_live = _Cfg(password="")
_h = _handler(_live)
checks["an open install really is open"] = _h._check_auth() is True
_live.web_password = HASH
checks["…and setting a password closes it without a restart"] = (
    _h._check_auth() is False)
_live.web_password = ""
checks["…and clearing it opens it again"] = _h._check_auth() is True

# ── the gate sits in front of POST, not only GET ─────────────────────
# A read behind a password is worth something; a write behind none is
# the whole problem.
_posted = []
_h = _handler(_Cfg(password=HASH),
              headers={"Host": "x", "Origin": "http://x",
                       "Content-Length": "0"})
_h.path = "/settings"
_h._check_csrf = lambda: True
_h._audit = lambda *a, **k: None
_h._page_settings = lambda: _posted.append("rendered")
_h._send_redirect = lambda loc: _posted.append("redirected")
_h._send_auth_required = lambda path="": _posted.append("asked for a password")
_h.do_POST()
checks["an unauthenticated POST is asked for a password"] = (
    _posted == ["asked for a password"])

# ── …except after the settings file was quarantined ──────────────────
# An empty password reaches the gate from two completely different
# situations and used to look the same from here. One Latin-1 byte in
# settings.json was enough to get to the second one.
_q = _Cfg(password="")
_q.settings_quarantined = True
checks["after a quarantine, an empty password is not an open door"] = (
    _handler(_q)._check_auth() is False)
# The way back in is the environment — `WEB_PASSWORD` never lived in
# the file that was lost, so it survives the quarantine.
_qp = _Cfg(password="hunter2")
_qp.settings_quarantined = True
checks["…but WEB_PASSWORD still gets the owner back in"] = (
    _handler(_qp, headers=_basic("", "hunter2"))._check_auth() is True)
checks["…and still keeps everyone else out"] = (
    _handler(_qp, headers=_basic("", "nope"))._check_auth() is False)
# The counter-direction, and the reason this is a flag and not simply
# "an empty password is refused": that would pass the three checks
# above and lock every fresh install out of the page where a password
# is set in the first place.
_fresh = _Cfg(password="")
_fresh.settings_quarantined = False
checks["…while an untouched install stays open"] = (
    _handler(_fresh)._check_auth() is True)

# ── …and the quarantine has to survive the restart ───────────────────
# `settings_quarantined` lives on the Config object and dies with the
# process, and the quarantine MOVES the damaged file away. So the next
# start finds no settings.json at all, `_load_persistent` returns at
# its first line, the flag is never set — and the gate that had just
# closed stood open again. One restart was enough; a host reboot or an
# overnight self-update is a restart (audit, 16.11.2026).
#
# The durable half is on disk and answers the question the gate
# actually asks: has anybody ever set this up? Until F10 that was
# `.settings_seen` (any save); since then `Config.setup_claimed` (a
# password or the "no password" choice saved once, test_firstrun_lock).
_restarted = _Cfg(password="")
_restarted.settings_ever_saved = lambda: True   # flag UNSET, as after a restart
_restarted.setup_claimed = lambda: True
checks["an instance that was configured before is not an open door"] = (
    _handler(_restarted)._check_auth() is False)
_never = _Cfg(password="")
_never.settings_ever_saved = lambda: False
_never.setup_claimed = lambda: False
checks["…while one that never was stays open"] = (
    _handler(_never)._check_auth() is True)
_restarted_pw = _Cfg(password="hunter2")
_restarted_pw.settings_ever_saved = lambda: True
checks["…and WEB_PASSWORD still gets the owner back in after a restart"] = (
    _handler(_restarted_pw, headers=_basic("", "hunter2"))._check_auth() is True)

# ── the same promise end to end, on a real Config ────────────────────
# The three above hand the gate a prepared answer. This one damages a
# real settings.json and reloads the real Config twice, which is how
# the hole was found: the first start looked right and the second did
# not. A stand-in cannot show that, because the whole defect is what
# `_load_persistent` does on its SECOND run.
import tempfile  # noqa: E402
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import config as _config_mod  # noqa: E402

_work = tempfile.mkdtemp()
_saved_env = {k: os.environ.get(k) for k in ("DATA_DIR", "WEB_PASSWORD")}
os.environ["DATA_DIR"] = _work
os.environ.pop("WEB_PASSWORD", None)
try:
    _real = _config_mod.Config.from_env()
    _real.web_password = "irrelevant, it goes away with the file"
    _real.save_persistent()
    with open(os.path.join(_work, "settings.json"), "w") as _f:
        _f.write("{ not json")
    _gates = []
    for _ in range(3):
        _c = _config_mod.Config.from_env()
        _gates.append(_handler(_c)._check_auth())
    checks["a real damaged settings.json closes the gate"] = _gates[0] is False
    checks["…and it is still closed after a restart"] = _gates[1] is False
    checks["…and after another one"] = _gates[2] is False
finally:
    for _k, _v in _saved_env.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v

# The counter-direction on the real object too: a genuinely fresh
# install, no settings.json ever written, must still open — otherwise
# nobody can reach the page where the first password is set.
_work2 = tempfile.mkdtemp()
os.environ["DATA_DIR"] = _work2
os.environ.pop("WEB_PASSWORD", None)
try:
    checks["…while a real fresh install is still open"] = (
        _handler(_config_mod.Config.from_env())._check_auth() is True)
finally:
    for _k, _v in _saved_env.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
