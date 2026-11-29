#!/usr/bin/env python3
"""One audit file, one lock — and sign-ins cannot push the rest out.

Two things about `audit.json`, both measured on 29.11.2026 on e2844b8
before anything here was changed.

**Two writers.** main.py built one `AuditLog` for the bots and
`WebUI.start` built a second one for the HTTP server, on the same file.
Each object locked against itself and not against the other, and every
record is read-modify-write. Two objects, two threads, 120 records each:
120 entries in the file, not 240. Half the trail gone, and an audit log
with gaps is believed all the same.

**One ring for everything.** The file keeps the newest 500 entries. A
failed sign-in is an entry, and so is a settings change. 600 failed
sign-ins after one settings change: the settings change was gone. So
somebody guessing passwords also wiped the record of what was done
before.

What holds now: every `AuditLog` on one path shares one lock, the Web UI
takes the log main.py built, and sign-ins have a share of the ring of
their own (`SIGNIN_SHARE`), so neither kind can push the other below its
share. Under the cap, nothing changes: the newest 500, in order.
"""

import json
import os
import sys
import tempfile
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import audit  # noqa: E402
import container_store  # noqa: E402
import srcslice  # noqa: E402

checks = {}


def _cfg(path):
    return types.SimpleNamespace(audit_file=path)


def _entries(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


work = tempfile.mkdtemp(prefix="ds-audit-")

# ── two objects on one file, two threads ─────────────────────────────
# The write is slowed a little so the two read-modify-writes overlap on
# every machine, not only on a busy one. With separate locks that loses
# entries every time; with one lock it costs only time.
path = os.path.join(work, "audit.json")
_real_write = container_store.atomic_write_json


def _slow_write(p, data, **kw):
    time.sleep(0.0005)
    return _real_write(p, data, **kw)


container_store.atomic_write_json = _slow_write
try:
    first, second = audit.AuditLog(_cfg(path)), audit.AuditLog(_cfg(path))

    def _writer(log, tag):
        for i in range(120):
            log.record("web", tag, "/api/pin", f"c{i}")

    threads = [threading.Thread(target=_writer, args=(log, tag))
               for log, tag in ((first, "a"), (second, "b"))]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
finally:
    container_store.atomic_write_json = _real_write
got = _entries(path)
checks["two AuditLog objects on one file, 2 × 120 records: all 240 in it"] = (
    len(got) == 240)
checks["…120 from each of them"] = (
    sum(1 for e in got if e["actor"] == "a") == 120
    and sum(1 for e in got if e["actor"] == "b") == 120)

# ── the Web UI takes the log it is given ─────────────────────────────
import contextlib  # noqa: E402
import io  # noqa: E402

import webprobe  # noqa: E402
import web_ui  # noqa: E402

shared = audit.AuditLog(_cfg(os.path.join(work, "shared.json")))
ui = None
with contextlib.redirect_stdout(io.StringIO()):
    try:
        ui = web_ui.WebUI(webprobe.real_config(password="pw"), checker=None,
                          bot=None, store=None, port=0, audit=shared)
        ui.start()
    except Exception as e:                                # noqa: BLE001
        print(f"WebUI: {type(e).__name__}: {e}")
try:
    checks["the Web UI writes into the audit log it was handed"] = (
        ui is not None and ui.server is not None
        and ui.server.audit is shared)
finally:
    if ui is not None and ui.server is not None:
        ui.server.shutdown()
        ui.server.server_close()

main_src = open(os.path.join(os.path.dirname(__file__), "..", "app",
                             "main.py"), encoding="utf-8").read()
call = srcslice.section(main_src, "web = WebUI(", ")\n",
                        label="main builds the Web UI")
checks["main.py hands its own audit log to the Web UI"] = (
    call is not None and "audit=audit_log" in call)

# ── sign-ins have their own share of the ring ────────────────────────
path = os.path.join(work, "ring.json")
log = audit.AuditLog(_cfg(path))
log.record("web", "admin", "/settings", "", {"language": "de"})
for _ in range(600):
    log.record("web", "?", "/login", "failed", {"from": "10.0.0.9"})
got = _entries(path)
checks["600 failed sign-ins after a settings change: the change is kept"] = (
    any(e["action"] == "/settings" for e in got))
checks["…the file stays at the cap"] = len(got) == audit.MAX_ENTRIES
checks["…and holds the newest sign-ins, all the room the change leaves"] = (
    sum(1 for e in got if e["action"] == "/login")
    == audit.MAX_ENTRIES - 1)

path = os.path.join(work, "ring2.json")
log = audit.AuditLog(_cfg(path))
for _ in range(5):
    log.record("web", "?", "/login", "failed", {"from": "10.0.0.9"})
for i in range(700):
    log.record("telegram", "1", "/pin", f"c{i}")
got = _entries(path)
signins = [e for e in got if e["action"] == "/login"]
checks["700 actions after 5 failed sign-ins: the sign-ins are kept"] = (
    len(signins) == 5)
checks["…and the actions fill the rest, newest last"] = (
    len(got) == audit.MAX_ENTRIES and got[-1].get("target") == "c699"
    and got[5].get("target") == f"c{700 - (audit.MAX_ENTRIES - 5)}")

path = os.path.join(work, "ring3.json")
log = audit.AuditLog(_cfg(path))
for i in range(800):
    if i % 2:
        log.record("web", "?", "/login", "failed", {"n": str(i)})
    else:
        log.record("web", "admin", "/api/pin", f"c{i}")
got = _entries(path)
n_sign = sum(1 for e in got if e["action"] == "/login")
checks["both kinds over their share: each keeps exactly its share"] = (
    len(got) == audit.MAX_ENTRIES
    and n_sign == getattr(audit, "SIGNIN_SHARE", None))
checks["…and the order in the file is still the order things happened"] = (
    [e.get("detail", {}).get("n") or e.get("target")[1:] for e in got]
    == sorted([e.get("detail", {}).get("n") or e.get("target")[1:]
               for e in got], key=int))

path = os.path.join(work, "ring4.json")
log = audit.AuditLog(_cfg(path))
for i in range(450):
    log.record("web", "admin", "/api/pin", f"c{i}")
got = _entries(path)
checks["under the cap nothing is dropped"] = len(got) == 450

# One entry in the file that is not an object (a hand edit, a stray
# value). The ring sorts entries by kind; measured on b8d5413 that raised
# on the stray value, the broad except swallowed it and the log stopped
# recording for good. It has to keep recording, and the stray value is
# the oldest, so it is the one that goes.
path = os.path.join(work, "ring5.json")
with open(path, "w", encoding="utf-8") as f:
    json.dump(["junk"] + [{"timestamp": "t", "source": "web", "actor": "a",
                           "action": "/x"} for _ in range(499)], f)
log = audit.AuditLog(_cfg(path))
out = io.StringIO()
with contextlib.redirect_stdout(out):
    log.record("web", "me", "/settings", "t")
got = _entries(path)
checks["a stray non-object in the file does not stop the log"] = (
    len(got) == 500 and isinstance(got[-1], dict)
    and got[-1].get("action") == "/settings")
checks["…the stray value is the one that went"] = "junk" not in got
checks["…and nothing was printed as an audit error"] = (
    "Audit log error" not in out.getvalue())

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
