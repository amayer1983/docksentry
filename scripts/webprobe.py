#!/usr/bin/env python3
"""One Web UI instance to send requests to, from the outside in.

Not a `test_*.py` file, so `verify.py` does not run it on its own: the
sign-in procedures share it (test_web_signin_guard, test_web_body_cap,
test_web_credentials_change, test_open_access_warning, test_setup_code).

What is real: a `Config` built by `Config.from_env()` on a throwaway
DATA_DIR, `create_handler` and everything under it, the session store as
`WebUI.start` builds it, and `do_GET`/`do_POST` reading the request off
`rfile` and writing the answer into `wfile`. One handler class per
instance, the way `WebUI` makes one, so whatever the class keeps between
requests is kept here too.

Stand-ins: no checker, no store, a bot that is switched off, the audit
log is a list, and the socket is a byte buffer whose reads are recorded,
so a test can say how much of a body the handler asked for.
"""

import atexit
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import config as _config_mod  # noqa: E402
import web_ui  # noqa: E402
import webauth  # noqa: E402

LANG = os.path.join(os.path.dirname(__file__), "..", "app", "lang")


def lang(code):
    with open(os.path.join(LANG, f"{code}.json"), encoding="utf-8") as f:
        return json.load(f)


class Body:
    """A request body that records what was asked of it.

    `claimed` bytes are what Content-Length will say; only `data` is
    really there. A read never hands out more than `data`, so a test can
    claim 128 MB without holding 128 MB.
    """

    def __init__(self, data=b""):
        self.data = data
        self.asked = []
        self._pos = 0

    def read(self, n=-1):
        self.asked.append(n)
        if n is None or n < 0:
            chunk = self.data[self._pos:]
        else:
            chunk = self.data[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk

    def readline(self, *a):
        return b""

    def most_asked(self):
        """The largest single read, -1 for "to the end", 0 for none."""
        if any(n is None or n < 0 for n in self.asked):
            return -1
        return max(self.asked, default=0)


class Audit:
    def __init__(self):
        self.entries = []

    def record(self, source, actor, action, target="", detail=None):
        self.entries.append({"source": source, "actor": actor,
                             "action": action, "target": target,
                             "detail": dict(detail or {})})


class Resp:
    def __init__(self, status, headers, text, log, body):
        self.status = status
        self.headers = headers
        self.text = text
        self.log = log
        self.body = body

    def __repr__(self):
        return (f"<{self.status} {self.headers!r} {self.text[:120]!r} "
                f"log={self.log[:200]!r}>")


_WORK = []


def _data_dir():
    """A fresh data directory, under one parent that goes when this
    process exits. `real_config` made one per call in /tmp and left it:
    1.38 million `ds-signin-*` were there on 03.12.2026. The Config it
    hands back keeps using it, so it cannot go before the procedure is
    done."""
    if not _WORK or not os.path.isdir(_WORK[-1]):
        # Again if a procedure removed the temp directory it was made in.
        _WORK.append(tempfile.mkdtemp(prefix="ds-webprobe-"))
        atexit.register(shutil.rmtree, _WORK[-1], True)
    return tempfile.mkdtemp(prefix="ds-signin-", dir=_WORK[-1])


def real_config(password=None, username=None, saved_once=True,
                setup_done=True, language="en", claimed=True):
    """A real Config on a fresh data directory.

    `password`/`username` go into the environment, as WEB_PASSWORD and
    WEB_USERNAME. `saved_once` saves settings once before the start that
    is handed back (with `web_setup_done` as `setup_done` says). With
    `claimed` that save carries a password, which is then taken out of
    settings.json again: an instance that was set up and lost its
    password, which is what the lock is for. Since F10 a save without a
    password or the "no password" choice no longer counts as set up
    (test_firstrun_lock); `claimed=False` is such a save."""
    work = _data_dir()
    names = ("DATA_DIR", "WEB_PASSWORD", "WEB_USERNAME", "LANGUAGE")
    keep = {k: os.environ.get(k) for k in names}
    os.environ["DATA_DIR"] = work
    for k in names[1:]:
        os.environ.pop(k, None)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            if saved_once:
                c = _config_mod.Config.from_env()
                c.language = language
                c.web_setup_done = bool(setup_done)
                if claimed:
                    c.web_password = webauth.hash_password("set-up-once")
                c.save_persistent()
                if claimed:
                    with open(c.settings_file, encoding="utf-8") as f:
                        kept = json.load(f)
                    kept.pop("web_password", None)
                    with open(c.settings_file, "w", encoding="utf-8") as f:
                        json.dump(kept, f)
            if password:
                os.environ["WEB_PASSWORD"] = password
            if username:
                os.environ["WEB_USERNAME"] = username
            c = _config_mod.Config.from_env()
    finally:
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return c


class Instance:
    """A Web UI the way one container runs it: one handler class, one
    server, many requests."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.cls = web_ui.create_handler(
            cfg, checker=None,
            bot=types.SimpleNamespace(t=None, enabled=False),
            store=None, restart_discord=lambda *_a, **_k: (True, "", ""))
        self.audit = Audit()
        self.server = types.SimpleNamespace(
            sessions=webauth.SessionStore(idle_seconds=3600,
                                          max_seconds=86400),
            audit=self.audit, token_seen={}, debug=False)
        #: The clock the sign-in pause runs on, when the tree has one.
        self.clock = [1000.0]
        self.guard = getattr(self.cls, "signin_guard", None)
        if self.guard is not None:
            self.guard._now = lambda: self.clock[0]

    def request(self, method, path, headers=None, body=b"",
                addr="10.0.0.1", length=None):
        hdrs = {"Host": "x"}
        if method == "POST":
            hdrs["Origin"] = "http://x"
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
            hdrs["Content-Length"] = str(len(body) if length is None
                                         else length)
        hdrs.update(headers or {})
        h = self.cls.__new__(self.cls)
        h.path = path
        h.command = method
        h.request_version = "HTTP/1.1"
        h.requestline = f"{method} {path} HTTP/1.1"
        h.client_address = (addr, 50000)
        h.headers = hdrs
        h.close_connection = False
        src = Body(body)
        h.rfile = src
        h.wfile = io.BytesIO()
        h.server = self.server
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            try:
                (h.do_GET if method == "GET" else h.do_POST)()
            except Exception as e:                          # noqa: BLE001
                return Resp(0, {}, f"RAISED {type(e).__name__}: {e}",
                            out.getvalue(), src)
        raw = h.wfile.getvalue().decode("utf-8", "replace")
        head, _sep, text = raw.partition("\r\n\r\n")
        lines = head.split("\r\n")
        try:
            status = int(lines[0].split()[1])
        except (IndexError, ValueError):
            status = 0
        got = {}
        for ln in lines[1:]:
            k, _s, v = ln.partition(":")
            got[k.strip().lower()] = v.strip()
        resp = Resp(status, got, text, out.getvalue(), src)
        # Every header line as sent, for a check that a header comes
        # exactly once (the dict above keeps only the last of a name).
        resp.head_lines = lines[1:]
        return resp

    # ── the requests the procedures send ─────────────────────────────
    def login(self, user, pw, addr="10.0.0.1"):
        from urllib.parse import urlencode
        body = urlencode({"username": user, "password": pw,
                          "next": "/"}).encode()
        return self.request("POST", "/login", body=body, addr=addr)

    def basic_get(self, user, pw, addr="10.0.0.1", path="/favicon.ico"):
        return self.request("GET", path, headers=basic(user, pw), addr=addr)

    def cookie_of(self, resp):
        sc = resp.headers.get("set-cookie", "")
        name = web_ui.SESSION_COOKIE + "="
        if not sc.startswith(name):
            return ""
        return sc[len(name):].split(";", 1)[0]

    def post_form(self, path, fields, headers=None, addr="10.0.0.1"):
        from urllib.parse import urlencode
        return self.request("POST", path, headers=headers,
                            body=urlencode(fields).encode(), addr=addr)


def basic(user, pw):
    import base64
    raw = base64.b64encode(f"{user}:{pw}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


def report(checks):
    bad = [k for k, v in checks.items() if not v]
    for k, v in checks.items():
        print(f"  {'✅' if v else '❌'} {k}")
    print("FAIL" if bad else "PASS")
    return 1 if bad else 0
