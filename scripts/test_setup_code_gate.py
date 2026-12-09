#!/usr/bin/env python3
"""While an instance waits for its setup code, nothing changes without it.

An instance nobody has set up yet is open, and its start log carries a
setup code (test_setup_code). Until a password is set or "no password"
is ticked, every state-changing request needs that code — whatever it
would change, and also when the value it brings is empty. One check in
front of the POST dispatch decides, not each handler.

What holds:

  * every POST route of `do_POST` — read off the source, so a route
    added later is in here without anyone listing it — is refused on an
    unclaimed instance without the code: the wizard, Settings and
    Connections send the person back with the reason, other forms go to
    the wizard (a plain urlencoded form from a script too), and a fetch,
    a JSON or multipart body or a request with `X-Setup-Code` gets a 403
    with the reason as JSON;
  * and nothing is written: no file in the data directory, no setting
    on the Config, no store, checker, bot, container backend or Discord
    restart touched, no thread started, nothing in the audit log as an
    accepted request;
  * with the code every one of them reaches its handler, and the code
    is not written into the audit log;
  * a path that is not a route is refused the same way, and GET
    /api/check starts no check (it never does since the status page's
    link became a POST button; the POST is one of the routes above);
  * once the instance is open by choice, or has a password, no route
    asks for the code;
  * neither chat bot takes /restore while the code is needed: the offer
    is refused, and a confirm that arrives anyway restores nothing. With
    the Web UI off (`WEB_UI`, off by default) there is nothing to set
    up, and both restore as before.

Driven through the real handler with a real Config on a throwaway data
directory (`webprobe`); everything the handler could act through is a
stand-in that records each touch.
"""

import ast
import json
import os
import sys
import threading
import types
from urllib.parse import quote, urlencode

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import webprobe as w  # noqa: E402
import audit as _audit  # noqa: E402
import web_ui  # noqa: E402

web_ui.FAILED_SIGNIN_DELAY = 0.0

APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
EN = w.lang("en")
WRONG = EN.get("web_setup_code_wrong", "\0missing")

checks = {}


# ── the routes, read off do_POST ─────────────────────────────────────
def post_routes():
    with open(os.path.join(APP, "web_ui.py"), encoding="utf-8") as f:
        tree = ast.parse(f.read())
    routes = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "do_POST":
            for sub in ast.walk(node):
                if (isinstance(sub, ast.Compare)
                        and isinstance(sub.left, ast.Name)
                        and sub.left.id == "path"
                        and len(sub.ops) == 1
                        and isinstance(sub.ops[0], ast.Eq)
                        and isinstance(sub.comparators[0], ast.Constant)
                        and isinstance(sub.comparators[0].value, str)):
                    if sub.comparators[0].value not in routes:
                        routes.append(sub.comparators[0].value)
    return routes


ROUTES = [r for r in post_routes() if r != "/login"]
checks["the POST routes are read off do_POST"] = (
    len(ROUTES) >= 30 and {"/settings", "/connections", "/api/wizard",
                           "/api/backup_import"} <= set(ROUTES))


# ── an instance whose every way to act is a tripwire ─────────────────
class Trip:
    """Anything the handler could act through. Every touch is logged."""

    def __init__(self, name, log):
        self.__dict__["_n"] = name
        self.__dict__["_log"] = log

    def __getattr__(self, attr):
        if attr.startswith("__"):
            raise AttributeError(attr)
        self._log.append(f"{self._n}.{attr}")
        return Trip(f"{self._n}.{attr}", self._log)

    def __setattr__(self, attr, value):
        self._log.append(f"{self._n}.{attr}=")

    def __call__(self, *a, **k):
        self._log.append(f"{self._n}()")
        return None


class RedactingAudit(w.Audit):
    """The audit stand-in, with the redaction the real log applies on
    every entry (`audit.redact`, called by `AuditLog.record`)."""

    def record(self, source, actor, action, target="", detail=None):
        super().record(source, actor, action, target,
                       _audit.redact(detail))


def instance(cfg):
    inst = w.Instance(cfg)
    inst.audit = inst.server.audit = RedactingAudit()
    inst.touched = []
    log = inst.touched
    inst.cls = web_ui.create_handler(
        cfg, checker=Trip("checker", log), bot=Trip("bot", log),
        store=Trip("store", log), backend=Trip("backend", log),
        restart_discord=lambda *a, **k: (log.append("restart_discord")
                                         or (True, "", "")))
    inst.guard = getattr(inst.cls, "signin_guard", None)
    if inst.guard is not None:
        inst.guard._now = lambda: inst.clock[0]
    return inst


def unclaimed():
    return instance(w.real_config(saved_once=False))


def code_of(cfg):
    fn = getattr(web_ui, "setup_code", None)
    return fn(cfg) if fn else "\0no setup_code"


def data_files(cfg):
    out = {}
    for root, _dirs, files in os.walk(cfg.data_dir):
        for fn in files:
            p = os.path.join(root, fn)
            try:
                with open(p, "rb") as f:
                    out[os.path.relpath(p, cfg.data_dir)] = f.read()
            except OSError:
                out[p] = None
    return out


def config_state(cfg):
    return {k: repr(v) for k, v in vars(cfg).items() if k != "_setup_code"}


WIZARD = [("web_username", "admin"), ("web_password", "pw-of-mine"),
          ("web_password_confirm", "pw-of-mine"), ("language", "de"),
          ("cron_schedule", "0 18 * * *"), ("auto_mode", "manual")]
# What each route is sent: enough that a handler which ran would change
# something. Anything not listed gets a form naming a container, a group
# and an id, which is what most of them act on.
FORMS = {
    "/settings": [("language", "de")],
    "/connections": [("conn_page", "1"), ("bot_label", "lab"),
                     ("telegram_allowed_users", "111, 666")],
    "/api/wizard": WIZARD,
}
GENERIC = [("name", "web"), ("container", "web"), ("group", "g"),
           ("id", "1"), ("action", "restart")]
BUNDLE = json.dumps({"schema_version": 1, "docksentry_version": "x",
                     "settings": {"discord_allowed_users": [],
                                  "language": "de"}}).encode()


def send(inst, route, code=None, fetch=False):
    """POST `route` the way its page does, with `code` or without."""
    started = []
    real_start = threading.Thread.start
    threading.Thread.start = lambda self: started.append(
        getattr(self, "_target", None))
    try:
        if route == "/api/backup_import":
            hdrs = {"Content-Type": "application/json",
                    "Sec-Fetch-Mode": "cors"}
            if code is not None:
                hdrs["X-Setup-Code"] = code
            r = inst.request("POST", route, headers=hdrs, body=BUNDLE)
        else:
            fields = list(FORMS.get(route, GENERIC))
            hdrs = {"Sec-Fetch-Mode": "cors"} if fetch else {}
            if code is not None:
                fields.append(("setup_code", code))
            r = inst.request("POST", route, headers=hdrs,
                             body=urlencode(fields).encode())
    finally:
        threading.Thread.start = real_start
    r.started = started
    return r


def refused(route, r, fetch=False):
    """Is `r` the refusal this route answers with?"""
    loc = r.headers.get("location", "")
    if route == "/api/backup_import" or fetch:
        try:
            err = json.loads(r.text).get("error")
        except ValueError:
            err = None
        return r.status == 403 and err == WRONG
    if route in ("/settings", "/connections"):
        return r.status == 303 and loc == route + "?error=" + quote(WRONG)
    return r.status == 303 and loc == "/setup?code=0"


def accepted(inst, route):
    return [e for e in inst.audit.entries if e["action"] == route]


# ── without the code: refused, nothing written ───────────────────────
not_refused, wrote = [], []
for route in ROUTES:
    inst = unclaimed()
    before = (data_files(inst.cfg), config_state(inst.cfg))
    inst.touched.clear()
    r = send(inst, route)
    after = (data_files(inst.cfg), config_state(inst.cfg))
    if not refused(route, r):
        not_refused.append(f"{route} → {r!r}")
    trace = []
    if before[0] != after[0]:
        trace.append("files " + ", ".join(sorted(
            set(before[0]) ^ set(after[0])
            | {k for k in after[0] if before[0].get(k) != after[0][k]})))
    if before[1] != after[1]:
        trace.append("config " + ", ".join(sorted(
            k for k in set(before[1]) | set(after[1])
            if before[1].get(k) != after[1].get(k))))
    if inst.touched:
        trace.append("touched " + ", ".join(inst.touched[:4]))
    if r.started:
        trace.append(f"{len(r.started)} thread(s)")
    if accepted(inst, route):
        trace.append("audited as accepted")
    if trace:
        wrote.append(f"{route}: " + "; ".join(trace))
checks[f"every POST route ({len(ROUTES)}) is refused without the code"] = (
    bool(ROUTES) and not not_refused)
for line in not_refused:
    print(f"      → not refused: {line}")
checks["…and none of them writes or starts anything"] = (
    bool(ROUTES) and not wrote)
for line in wrote:
    print(f"      → wrote: {line}")
for route in ("/connections", "/api/backup_import", "/settings"):
    checks[f"…{route} among them"] = (
        route in ROUTES and not any(x.startswith(route + " ")
                                    or x.startswith(route + ":")
                                    for x in not_refused + wrote))

# A page's fetch gets JSON rather than a redirect it cannot follow.
inst = unclaimed()
r = send(inst, "/api/test_channel", fetch=True)
checks["a fetch from a page is refused with the reason as JSON"] = (
    refused("/api/test_channel", r, fetch=True) and not inst.touched)

# A wrong code is refused as well (and counted, test_setup_code).
inst = unclaimed()
r = send(inst, "/api/pin", code="ABCD-EFGH"
         if code_of(inst.cfg) != "ABCD-EFGH" else "HGFE-DCBA")
checks["a wrong code is refused the same way"] = (
    refused("/api/pin", r) and not inst.touched)

inst = unclaimed()
r = inst.post_form("/api/no_such_route", GENERIC)
checks["a path that is no route is refused before the dispatch"] = (
    refused("/api/no_such_route", r) and not accepted(inst,
                                                      "/api/no_such_route"))

inst = unclaimed()
started = []
_real = threading.Thread.start
threading.Thread.start = lambda self: started.append(1)
try:
    r = inst.request("GET", "/api/check")
finally:
    threading.Thread.start = _real
checks["GET /api/check starts no check while the code is needed"] = (
    not started and not inst.touched and r.status == 405)
checks["…while the pages themselves are still served"] = (
    inst.request("GET", "/setup").status == 200)

# ── with the code: every route reaches its handler ───────────────────
blocked, leaked = [], []
for route in ROUTES:
    inst = unclaimed()
    code = code_of(inst.cfg)
    r = send(inst, route, code=code.lower())
    if refused(route, r) or not accepted(inst, route):
        blocked.append(f"{route} → {r!r}")
    if any(code in json.dumps(e) or code.lower() in json.dumps(e)
           for e in inst.audit.entries):
        leaked.append(route)
checks["with the code every route reaches its handler"] = (
    bool(ROUTES) and not blocked)
for line in blocked:
    print(f"      → still refused: {line}")
checks["…and the code is not written into the audit log"] = (
    bool(ROUTES) and not leaked)
if leaked:
    print(f"      → in the audit: {leaked}")

# ── set up: nothing asks any more ────────────────────────────────────
asked = []
for label, make in (
        ("open by choice", lambda: w.real_config(saved_once=False)),
        ("password", lambda: w.real_config(password="hunter2",
                                           saved_once=False))):
    for route in ROUTES:
        cfg = make()
        if label == "open by choice":
            cfg.web_auth_disabled = True
        inst = instance(cfg)
        hdrs = w.basic("admin", "hunter2") if label == "password" else {}
        fields = list(FORMS.get(route, GENERIC))
        if route == "/api/backup_import":
            hdrs = dict(hdrs, **{"Content-Type": "application/json",
                                 "Sec-Fetch-Mode": "cors"})
            r = inst.request("POST", route, headers=hdrs, body=BUNDLE)
        else:
            _real = threading.Thread.start
            threading.Thread.start = lambda self: None
            try:
                r = inst.request("POST", route, headers=hdrs,
                                 body=urlencode(fields).encode())
            finally:
                threading.Thread.start = _real
        if refused(route, r) or not accepted(inst, route):
            asked.append(f"{label} {route} → {r!r}")
checks["open by choice or with a password, no route asks for the code"] = (
    bool(ROUTES) and not asked)
for line in asked[:6]:
    print(f"      → asked: {line}")


# ── the chat bots ────────────────────────────────────────────────────
import telegram_bot  # noqa: E402
import discord_bot  # noqa: E402

RESTORE = {"schema_version": 1, "docksentry_version": "x",
           "settings": {"web_password": "hash", "language": "de"}}


def tg_bot(cfg):
    b = telegram_bot.TelegramBot.__new__(telegram_bot.TelegramBot)
    b.config = cfg
    b.sent = []
    b.send_message = lambda text, reply_markup=None, **kw: b.sent.append(
        (text, reply_markup))
    b.t = lambda key, **kw: key
    b.fetched = []
    b._download_file = lambda fid: (b.fetched.append(fid)
                                    or json.dumps(RESTORE).encode())
    b.store = Trip("store", [])
    return b


restored = []
_real_restore = None
try:
    import backup as _backup
    _real_restore = _backup.restore
    _backup.restore = lambda *a, **k: (restored.append(1)
                                       or (["settings"], [], 0))
    cfg = w.real_config(saved_once=False)
    cfg.web_ui = True
    b = tg_bot(cfg)
    b._offer_restore({"file_name": "b.json", "file_size": 90,
                      "file_id": "f1"})
    checks["Telegram: no restore is offered while the code is needed"] = (
        not getattr(b, "_pending_restores", None) and not b.fetched
        and [s for s, _m in b.sent] == ["restore_needs_setup"])
    import time as _time
    b._pending_restores = {"tok": {"bundle": RESTORE, "user": "",
                                   "created": _time.time()}}
    msg, applied = b._do_restore("tok")
    checks["…and a confirm that arrives anyway restores nothing"] = (
        not restored and applied is False and msg == "restore_needs_setup")
    cfg.web_auth_disabled = True
    restored.clear()
    b = tg_bot(cfg)
    b._offer_restore({"file_name": "b.json", "file_size": 90,
                      "file_id": "f1"})
    tok = next(iter(getattr(b, "_pending_restores", None) or {}), None)
    applied = b._do_restore(tok)[1] if tok else False
    checks["…once set up, it is offered and restores as before"] = (
        tok is not None and applied is True and restored == [1])
    cfg = w.real_config(saved_once=False)
    cfg.web_ui = False
    restored.clear()
    b = tg_bot(cfg)
    b._offer_restore({"file_name": "b.json", "file_size": 90,
                      "file_id": "f1"})
    tok = next(iter(getattr(b, "_pending_restores", None) or {}), None)
    applied = b._do_restore(tok)[1] if tok else False
    checks["…and with the Web UI off nothing waits for a setup"] = (
        tok is not None and applied is True and restored == [1])

    restored.clear()
    class _Discord(discord_bot.DiscordBot):
        t = property(lambda self: (lambda key, **kw: key))

    d = _Discord.__new__(_Discord)
    d.config = w.real_config(saved_once=False)
    d.config.web_ui = True
    d.store = Trip("store", [])
    d.log = lambda *a, **k: None
    fetched = []
    import urllib.request as _ur
    _real_open = _ur.urlopen
    _ur.urlopen = lambda *a, **k: fetched.append(a) or (_ for _ in ()).throw(
        OSError("no network here"))
    try:
        said = d._cmd_restore({"file": "1"}, {"data": {"resolved": {
            "attachments": {"1": {"filename": "b.json", "size": 90,
                                  "url": "https://cdn.invalid/b.json"}}}}})
    finally:
        _ur.urlopen = _real_open
    checks["Discord: /restore is refused while the code is needed"] = (
        str(said) == "restore_needs_setup" and not fetched)
    said = d._run_restore({"bundle": RESTORE})
    checks["…and a confirmed one restores nothing"] = (
        not restored and str(said) == "restore_needs_setup")
    d.config.web_auth_disabled = True
    restored.clear()
    said = d._run_restore({"bundle": RESTORE})
    checks["…once set up, a confirmed one restores as before"] = (
        restored == [1] and "restore_done" in str(said))
    d.config = w.real_config(saved_once=False)
    d.config.web_ui = False
    restored.clear()
    said = d._run_restore({"bundle": RESTORE})
    checks["…and with the Web UI off, here too"] = (
        restored == [1] and "restore_done" in str(said))
finally:
    if _real_restore is not None:
        _backup.restore = _real_restore

# ── the wizard page offers no button the gate refuses ────────────────
# Its header carried the Simple/Advanced toggle (a POST with no code):
# a click landed on the wizard with "The setup code is missing or
# wrong" for a code nobody had typed (review of S2, 29.11.2026). Before
# the setup the header has no POST button; after it, as before.
import re  # noqa: E402

inst = unclaimed()
r = inst.request("GET", "/setup")
checks["the wizard page posts nothing but the wizard"] = (
    r.status == 200
    and re.findall(r'<form[^>]*action="([^"]+)"', r.text) == ["/api/wizard"])
_h = inst.cls.__new__(inst.cls)
_h.path, _h.headers = "/", {"Host": "x"}
_h._own_container_name_safe = lambda: "docksentry"
_unclaimed_forms = re.findall(r'<form[^>]*action="([^"]+)"',
                              _h._render_page("<p>x</p>"))
inst = instance(w.real_config(saved_once=True))
_h = inst.cls.__new__(inst.cls)
_h.path, _h.headers = "/", {"Host": "x"}
_h._own_container_name_safe = lambda: "docksentry"
_set_up_forms = re.findall(r'<form[^>]*action="([^"]+)"',
                           _h._render_page("<p>x</p>"))
checks["…its header has no toggle or self-update button until the setup, "
       "and both after it"] = (
    _unclaimed_forms == []
    and _set_up_forms == ["/api/selfupdate", "/api/ui_mode"])

# ── the two clauses of the form-or-fetch decision ────────────────────
# A form that carries the code as the header (a script with -H) is
# answered as a fetch is, with the reason as JSON — not sent to the
# wizard page.
_route = next((r for r in ROUTES if r not in (
    "/settings", "/connections", "/api/wizard", "/api/backup_import")), None)
if _route is None:
    print("  ❌ no plain form route is left to ask the code of")
    print("FAIL")
    sys.exit(1)
inst = unclaimed()
r = inst.request("POST", _route, headers={"X-Setup-Code": "WRNG-CODE"},
                 body=urlencode(GENERIC).encode())
checks["a form with a wrong code in X-Setup-Code gets the reason as "
       "JSON"] = refused(_route, r, fetch=True) and not accepted(inst, _route)
# A form body over the POST cap is not read for its code: only the
# import route lets one through `_body_refused`, and the code in it does
# not count.
inst = unclaimed()
_pad = [("pad", "x" * (web_ui.MAX_POST_BYTES + 10)),
        ("setup_code", code_of(inst.cfg))]
r = inst.request("POST", "/api/backup_import",
                 body=urlencode(_pad).encode())
checks["a form body over the cap is not read for its setup code"] = (
    r.status == 303 and r.headers.get("location", "") == "/setup?code=0"
    and not accepted(inst, "/api/backup_import"))

# ── a large import refused for its missing code: the answer arrives ──
# Over a real socket: the refusal used to go out with the upload still on
# the wire, and the client lost it to a broken pipe (0df99fe: 37 of 50
# for a 1.9 MB bundle). The body is read and dropped first now.
import http.client  # noqa: E402

_cfg = w.real_config(saved_once=False)
_cls = web_ui.create_handler(
    _cfg, checker=None, bot=types.SimpleNamespace(t=None, enabled=False),
    store=None, restart_discord=lambda *_a, **_k: (True, "", ""))
_srv = web_ui._QuietHTTPServer(("127.0.0.1", 0), _cls)
_port = _srv.server_address[1]
threading.Thread(target=_srv.serve_forever, daemon=True).start()
_b = "----dsgate"
_big = (f"--{_b}\r\nContent-Disposition: form-data; name=\"file\"; "
        f"filename=\"docksentry-backup.json\"\r\nContent-Type: "
        f"application/json\r\n\r\n").encode() + json.dumps(
    {"settings": {}, "pad": "x" * (1900 * 1024)}).encode() + \
    f"\r\n--{_b}--\r\n".encode()
_answers = []
try:
    for _i in range(20):
        try:
            _c = http.client.HTTPConnection("127.0.0.1", _port, timeout=10)
            _c.request("POST", "/api/backup_import", body=_big, headers={
                "Content-Type": f"multipart/form-data; boundary={_b}",
                "Origin": f"http://127.0.0.1:{_port}"})
            _r = _c.getresponse()
            _answers.append((_r.status, json.loads(_r.read() or b"{}")
                             .get("error") == WRONG))
            _c.close()
        except Exception as e:                              # noqa: BLE001
            _answers.append((type(e).__name__, False))
    # The race above is how a user meets it, but it does not lose every
    # time: on a busy machine all 20 answers can arrive without the drain
    # (the ratchet run of 30.11. kept that mutation green). This asks the
    # order itself: headers and the first 64 kB, then nothing — an answer
    # before the rest is on the wire means the body was not read first.
    import socket as _socket  # noqa: E402

    def _json_or_none(raw):
        try:
            return json.loads(raw).get("error")
        except Exception:                                   # noqa: BLE001
            return None
    _payload = _big
    _head = (
        f"POST /api/backup_import HTTP/1.1\r\nHost: 127.0.0.1:{_port}\r\n"
        f"Origin: http://127.0.0.1:{_port}\r\nContent-Type: multipart/"
        f"form-data; boundary={_b}\r\nContent-Length: {len(_big)}\r\n"
        f"Connection: close\r\n\r\n").encode()
    _s = None
    try:
        _s = _socket.create_connection(("127.0.0.1", _port), timeout=10)
        _s.sendall(_head + _payload[:64 * 1024])
        _s.settimeout(1.5)
        try:
            _early = _s.recv(1)
        except _socket.timeout:
            _early = b""
        _s.settimeout(10)
        _late = b""
        if not _early:
            _s.sendall(_payload[64 * 1024:])
            while True:
                _chunk = _s.recv(65536)
                if not _chunk:
                    break
                _late += _chunk
    except OSError as e:
        _early, _late = f"{type(e).__name__}".encode(), b""
    finally:
        if _s is not None:
            _s.close()
finally:
    _srv.shutdown()
    _srv.server_close()
checks["a 1.9 MB import without the code: the refusal arrives, 20 of 20"] = (
    _answers == [(403, True)] * 20)
if _answers != [(403, True)] * 20:
    print(f"      → answers {sorted(set(map(str, _answers)))}")
checks["…no answer before the whole upload is in, and then the refusal"] = (
    _early == b"" and _late.startswith(b"HTTP/1.") and b" 403 " in
    _late.split(b"\r\n", 1)[0]
    and _json_or_none(_late.partition(b"\r\n\r\n")[2]) == WRONG)
if _early:
    print(f"      → answered after 64 kB of {len(_big)} bytes")

checks["the bots' refusal is in every language"] = all(
    w.lang(c.split(".")[0]).get("restore_needs_setup")
    for c in os.listdir(os.path.join(APP, "lang")) if c.endswith(".json"))

sys.exit(w.report(checks))
