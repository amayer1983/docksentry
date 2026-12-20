#!/usr/bin/env python3
"""A state file that is not UTF-8, or not the shape it should be, is
read as unreadable — never as an exception in the middle of something.

`json.load` on a file with one stray Latin-1 byte raises
UnicodeDecodeError. That is a ValueError, but not a JSONDecodeError and
not an OSError, so every reader that caught exactly those two let it
through. Measured on 29.11.2026 on e2844b8: `is_pinned('db')` on a pin
list with one bad byte raised instead of answering "yes, protected",
`get_notes()` raised, and so did the readers of update_history.json,
the disk-warning state, the weekly-report state and the History page.

The history file had a second problem: four writers and readers, each
with its own copy of the read and its own "keep the last 100". A
history that parsed as an object instead of a list took the next
update's record down with it (`dict.append`).

What holds now: the readers here answer as for a damaged file — the
protection lists fail closed, the rest come back empty and say so in
the log — and update_history.json has one reader and one writer
(`read_history`, `append_history`) with one cap, `HISTORY_KEEP`.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import container_store  # noqa: E402
from container_store import ContainerStore  # noqa: E402

checks = {}
BAD = b'["db\xff"]'           # one Latin-1 byte, otherwise fine
BAD_DICT = b'{"db": "caf\xe9"}'


def _try(fn, *a, **kw):
    """(result, raised, printed)."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            return fn(*a, **kw), None, out.getvalue()
        except Exception as e:                            # noqa: BLE001
            return None, f"{type(e).__name__}: {e}", out.getvalue()


def _store(tmp):
    cfg = types.SimpleNamespace()
    for stem in ("pinned", "autoupdate", "update_windows",
                 "ask_before_major", "trust_running", "cooldown",
                 "protect_stop", "major_pending", "groups", "notes",
                 "links"):
        setattr(cfg, f"{stem}_file", os.path.join(tmp, f"{stem}.json"))
    return ContainerStore(cfg)


def _json_of(path):
    """What the file holds now, or None when it does not parse."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write(path, data):
    with open(path, "wb") as f:
        f.write(data)


work = tempfile.mkdtemp(prefix="ds-bytes-")

# ── the per-container lists ──────────────────────────────────────────
st = _store(work)
_write(st.pinned_file, BAD)
_write(st.ask_before_major_file, BAD)
_write(st.protect_stop_file, BAD)
_write(st.notes_file, BAD_DICT)
r, err, said = _try(st.is_pinned, "db")
checks["a pin list with a stray byte: is_pinned answers yes, no exception"] = (
    err is None and r is True)
checks["…and says it could not read the file"] = "Failed to read" in said
r, err, _ = _try(st.get_pinned)
checks["…get_pinned comes back empty instead of raising"] = (
    err is None and r == [])
r, err, _ = _try(st.is_ask_before_major, "db")
checks["ask-before-major with a stray byte: asks"] = err is None and r is True
r, err, _ = _try(st.is_protect_stop, "db")
checks["stop protection with a stray byte: protected"] = (
    err is None and r is True)
r, err, said = _try(st.get_notes)
checks["notes with a stray byte: empty, no exception"] = (
    err is None and r == {})
checks["…and said in the log"] = "Failed to read" in said

# ── update_history.json: one reader ──────────────────────────────────
hist = os.path.join(work, "update_history.json")
read_history = getattr(container_store, "read_history", None)
append_history = getattr(container_store, "append_history", None)
keep = getattr(container_store, "HISTORY_KEEP", None)
checks["update_history.json has one reader and one writer"] = (
    callable(read_history) and callable(append_history) and keep == 100)

if callable(read_history):
    _write(hist, b'[{"container": "caf\xe9"}]')
    r, err, said = _try(read_history, hist)
    checks["a history with a stray byte reads as empty"] = (
        err is None and r == [])
    checks["…and the log says why"] = "Failed to read" in said
    _write(hist, b'{"container": "db"}')
    r, err, said = _try(read_history, hist)
    checks["a history that is an object reads as empty, and says so"] = (
        err is None and r == [] and "Failed to read" in said)
    _write(hist, json.dumps([{"container": "a"}, "junk", 3,
                             {"container": "b"}]).encode())
    r, err, _ = _try(read_history, hist)
    checks["…entries that are not objects are left out"] = (
        err is None and isinstance(r, list) and len(r) == 2
        and all(isinstance(h, dict) for h in r)
        and [h.get("container") for h in r] == ["a", "b"])
    os.unlink(hist)
    r, err, said = _try(read_history, hist)
    checks["a missing history is empty and nothing is said"] = (
        err is None and r == [] and said == "")

# The writers, through their real entry points.
from update_checker import UpdateChecker  # noqa: E402

ck = UpdateChecker.__new__(UpdateChecker)
ck.config = types.SimpleNamespace(history_file=hist)
ck._backend = types.SimpleNamespace(name="local")
_write(hist, b'[{"container": "caf\xe9"}]')
_r, err, _ = _try(ck._save_history, "db", "reg/db:1", True, "ok")
after = _json_of(hist)
checks["an update recorded onto a history with a stray byte goes in"] = (
    err is None and isinstance(after, list)
    and [h.get("container") for h in after] == ["db"])
_write(hist, b'{"not": "a list"}')
_r, err, _ = _try(ck._save_history, "db", "reg/db:1", True, "ok")
after = _json_of(hist)
checks["…onto a history that is an object, too (it raised before)"] = (
    err is None and isinstance(after, list) and len(after) == 1)
_write(hist, json.dumps([{"container": f"c{i}"} for i in range(150)]).encode())
_try(ck._save_history, "db", "reg/db:1", True, "ok")
after = _json_of(hist)
checks["…and the history keeps the newest 100"] = (
    isinstance(after, list) and len(after) == 100 and after[-1]["container"] == "db"
    and after[0]["container"] == "c51")

import selfupdate  # noqa: E402

ctx = types.SimpleNamespace(config=types.SimpleNamespace(history_file=hist))
_write(hist, b'[{"container": "caf\xe9"}]')
_r, err, said = _try(selfupdate.save_history, ctx, "docksentry",
                     "amayer/docksentry:latest", "2026-11-01", "2026-11-20")
after = _json_of(hist)
checks["a self-update recorded onto a history with a stray byte goes in"] = (
    err is None and isinstance(after, list)
    and [h.get("container") for h in after] == ["docksentry"])
_write(hist, json.dumps([{"container": f"c{i}"} for i in range(150)]).encode())
_try(selfupdate.save_history, ctx, "docksentry", "img", "a", "b")
after = _json_of(hist)
checks["…and keeps the same newest 100"] = (
    isinstance(after, list) and len(after) == 100 and after[-1]["container"] == "docksentry")

fill = getattr(selfupdate, "fill_in_version", None)
checks["the start fills in the self-update version through one function"] = (
    callable(fill))
if callable(fill):
    rows = [{"container": f"c{i}", "detail": "x"} for i in range(150)]
    rows.append({"container": "docksentry",
                 "detail": "🗓️ a → b (selfupdate v1.0 → ?)"})
    _write(hist, json.dumps(rows).encode())
    r, err, _ = _try(fill, hist, "2.0")
    after = _json_of(hist)
    checks["…it fills in the version"] = (
        err is None and r is True and isinstance(after, list)
        and after[-1]["detail"].endswith("(selfupdate v1.0 → v2.0)"))
    checks["…and writes back no more than the newest 100"] = (
        isinstance(after, list) and len(after) == 100)
    _write(hist, b'[{"detail": "\xff \xe2\x86\x92 ?)"}]')
    r, err, _ = _try(fill, hist, "2.0")
    checks["…a history with a stray byte is left alone"] = (
        err is None and r is False)

main_src = open(os.path.join(HERE, "..", "app", "main.py"),
                encoding="utf-8").read()
checks["…and main.py's start fills it in through that function"] = (
    "selfupdate.settle_history_row(\n                config.history_file" in main_src)

# ── weekly report ────────────────────────────────────────────────────
import weekly_report  # noqa: E402

_write(hist, b'[{"container": "caf\xe9", "timestamp": "x"}]')
wcfg = types.SimpleNamespace(history_file=hist, data_dir=work,
                             weekly_report_state_file=os.path.join(
                                 work, "weekly.json"))
r, err, _ = _try(weekly_report.collect_stats, wcfg)
checks["the weekly report over a history with a stray byte: no exception"] = (
    err is None and isinstance(r, dict))
_write(wcfg.weekly_report_state_file, b'{"last": "\xff"}')
r, err, _ = _try(weekly_report._read_state, wcfg.weekly_report_state_file)
checks["…its own state with a stray byte reads as empty"] = (
    err is None and r == {})

# ── disk warning state ───────────────────────────────────────────────
dck = UpdateChecker.__new__(UpdateChecker)
dck.config = types.SimpleNamespace(
    disk_warn_percent=50,
    disk_warn_state_file=os.path.join(work, "disk_warn_state.json"))
dck.get_disk_usage = lambda: (90.0, 10 * 1024**3, 100 * 1024**3)
_write(dck.config.disk_warn_state_file, b'{"last_warn": "\xff"}')
r, err, _ = _try(dck.check_disk_usage)
checks["a disk-warning state with a stray byte: warns, no exception"] = (
    err is None and r is not None and r[0] == "warn")
_write(dck.config.disk_warn_state_file, b'["not", "an object"]')
r, err, _ = _try(dck.check_disk_usage)
checks["…a state that is a list: warns too"] = (
    err is None and r is not None and r[0] == "warn")

# ── the History page ─────────────────────────────────────────────────
import webprobe  # noqa: E402

with contextlib.redirect_stdout(io.StringIO()):
    cfg = webprobe.real_config()
cfg.web_auth_disabled = True
_write(cfg.history_file, b'[{"container": "caf\xe9"}]')
_write(cfg.monitor_events_file, b'[{"container": "caf\xe9"}]')
from audit import AuditLog  # noqa: E402

inst = webprobe.Instance(cfg)
# The page lists the audit trail too; the probe's stand-in is a list.
inst.server.audit = AuditLog(cfg)
resp = inst.request("GET", "/history")
checks["the History page over a history and events with a stray byte: 200"] = (
    resp.status == 200 and not resp.text.startswith("RAISED"))
_write(cfg.history_file, json.dumps([{"container": "nightly-db",
                                      "timestamp": "2026-11-29 10:00:00",
                                      "success": True}]).encode())
_write(cfg.monitor_events_file, b"[]")
resp = inst.request("GET", "/history")
checks["…and over a readable one it lists the entry (the page works)"] = (
    resp.status == 200 and "nightly-db" in resp.text)

sys.exit(webprobe.report(checks))
