#!/usr/bin/env python3
"""Four promises the 3.0 audit found kept by nothing the suite could see.

Each one was measured there by removing the line that keeps it and
running the whole suite: every procedure stayed green. The behaviour
itself was right in each case — what was missing was a check that goes
red when it is not. So this file drives the real code at each point,
both directions, and the ratchet (`test_guard_mutations.py`) breaks
each line and asks this file to notice.

* A15 — the disk warning is said once a day, and that survives a
  restart: `check_disk_usage` keeps the day in a state file and answers
  "silent", and `Scheduler._check_disk_space` must then say nothing and
  start no cleanup, even in a fresh process whose in-memory 23-hour
  stamp is empty.
* A16 — maintenance mode keeps Telegram quiet for automatic messages
  (`send_message(auto=True)`), as the notifier already does for the
  other channels. A command's answer still goes out.
* A18 — #35: an update whose pull and recreate both "succeed" while the
  container still runs the previous image is a failure, rolled back,
  not an OK.
* A90 — `_link_anchor` is the last check before a stored link becomes an
  `href`; an unsafe scheme comes out as no link at all, whoever calls it.

What is swapped out is the environment only: the disk size, the
Telegram HTTP call, the container CLI, the clock where one is read.
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import types
from datetime import datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import maintenance                                       # noqa: E402
import telegram_bot                                      # noqa: E402
import web_ui                                            # noqa: E402
from i18n import get_translator                          # noqa: E402
from scheduler import Scheduler                          # noqa: E402
from update_checker import UpdateChecker                 # noqa: E402

checks = {}
_TMP = tempfile.mkdtemp(prefix="ds-gates-")


def _res(rc=0, out="", err=""):
    return types.SimpleNamespace(returncode=rc, stdout=out, stderr=err)


# ── A15: the once-a-day disk warning survives a restart ──────────────

def disk_after_restart(last_warn):
    """A fresh scheduler (as after a restart) on a disk 95 % full whose
    state file says the last warning was at `last_warn` (None: never).
    Returns (messages sent, cleanups started)."""
    d = tempfile.mkdtemp(dir=_TMP)
    state = os.path.join(d, "disk_warn_state.json")
    if last_warn is not None:
        with open(state, "w", encoding="utf-8") as f:
            json.dump({"last_warn": last_warn.isoformat(timespec="seconds"),
                       "percent": 95}, f)
    cfg = types.SimpleNamespace(disk_warn_percent=85,
                                disk_warn_state_file=state,
                                disk_warn_auto_cleanup=True)
    chk = UpdateChecker.__new__(UpdateChecker)
    chk.config = cfg
    chk.get_disk_usage = lambda: (95, 5 * 1024 ** 3, 100 * 1024 ** 3)
    chk.reclaimable_bytes = lambda: 0
    sent, cleanups = [], []

    class Bot:
        enabled = True
        notifier = None
        broadcast = None

        def send_message(self, msg, auto=False):
            sent.append(msg)

        t = staticmethod(get_translator("en"))

        def cleanup_guarded(self, checker):
            cleanups.append(checker)
            return True, "freed 0 B"

    s = Scheduler(cfg, chk, Bot())
    with contextlib.redirect_stdout(io.StringIO()):
        s._check_disk_space()
        box = getattr(s, "_outbox", None)
        if box is not None:
            box.drain(10)
    return sent, cleanups


_sent, _clean = disk_after_restart(datetime.now() - timedelta(hours=1))
checks["a restart an hour after the disk warning says nothing again"] = (
    _sent == [])
checks["…and starts no second cleanup"] = _clean == []
# Counter-direction: the same restart a day later warns and cleans, so the
# silence above is the persisted day and not a scheduler that never speaks.
_sent, _clean = disk_after_restart(datetime.now() - timedelta(hours=30))
checks["a day later the same restart warns once"] = (
    len(_sent) >= 1 and "Disk usage at 95%" in _sent[0])
checks["…and runs the cleanup once"] = len(_clean) == 1
_sent, _clean = disk_after_restart(None)
checks["a disk never warned about warns at once"] = (
    len(_sent) >= 1 and len(_clean) == 1)

# ── A16: maintenance keeps Telegram's automatic messages back ────────

def telegram_sends(maint, auto):
    d = tempfile.mkdtemp(dir=_TMP)
    cfg = types.SimpleNamespace(
        channel_telegram_enabled=True, bot_token="123:abc", chat_id="42",
        bot_label="", telegram_topic_id=None, quiet_hours_start="",
        quiet_hours_end="", language="en",
        maintenance_file=os.path.join(d, "maintenance.json"))
    if maint:
        maintenance.enable(cfg)                  # "forever": no clock read
    b = telegram_bot.TelegramBot.__new__(telegram_bot.TelegramBot)
    b.config = cfg
    b._migration_notice_pending = False
    calls = []
    b.api_call = (lambda method, data, **kw:
                  calls.append(data.get("text")) or {"ok": True,
                                                     "result": {}})
    with contextlib.redirect_stdout(io.StringIO()):
        got = b.send_message("⚠️ web exited (code 1)", auto=auto)
    return calls, got


_calls, _got = telegram_sends(maint=True, auto=True)
checks["maintenance on: an automatic Telegram message is not sent"] = (
    _calls == [] and _got is None)
_calls, _got = telegram_sends(maint=False, auto=True)
checks["maintenance off: the same message goes out"] = (
    _calls == ["⚠️ web exited (code 1)"])
_calls, _got = telegram_sends(maint=True, auto=False)
checks["maintenance on: an answer to a command still goes out"] = (
    _calls == ["⚠️ web exited (code 1)"])

# ── A18: still the old image after a "successful" recreate (#35) ─────

def standalone_update(pulled, running):
    """The real `_update_standalone` on a stand-in CLI that reports
    `pulled` as the pulled image's ID and `running` as the ID the new
    container runs. Returns (ok, message, rolled back)."""
    rolled = []
    c = UpdateChecker.__new__(UpdateChecker)
    c.config = types.SimpleNamespace(docker_stop_timeout=10,
                                     container_cli="docker", debug=False)

    class Backend:
        def run(self, args, timeout=None):
            if args[:4] == ["image", "inspect", "--format", "{{.Id}}"]:
                return _res(0 if pulled else 1, pulled)
            if args[:3] == ["inspect", "--format", "{{.Image}}"]:
                return _res(0 if running else 1, running)
            if args[:1] == ["inspect"] and "--format" not in args:
                return _res(0, '[{"Name": "/web", "Config": {"Image": '
                               '"nginx:1.25", "Env": [], "Labels": {}}, '
                               '"HostConfig": {"RestartPolicy": {"Name": '
                               '"no"}, "Binds": [], "PortBindings": {}}, '
                               '"Mounts": []}]')
            return _res(0, "")

        def __getattr__(self, verb):
            if verb.startswith("_"):
                raise AttributeError(verb)
            return lambda *a, **kw: _res(0, "")

    c._backend = Backend()
    for name in ("_debug", "_trace", "_save_history"):
        setattr(c, name, lambda *a, **kw: None)
    c._lifecycle_timeout = lambda: 30
    c._container_exists = lambda n: True
    c._rename_container = lambda src, dst: True
    c._stop_container = lambda n, inspect_config=None: (True, "")
    c._get_image_defaults = lambda img: {}
    c._image_config = lambda img: {}
    c._cgroup_version = lambda backend: 2
    c._get_image_created = lambda img: ""
    c._get_image_size = lambda img: 0
    c._get_image_version_label = lambda img: ""
    c._format_version_arrow = lambda a, b: ""
    c._layer_farewell = lambda n: ""
    c._tail_logs = lambda n, lines=10: ""
    c._health_output = lambda n: ""
    c._compose_files = lambda cf, wd: []
    c._wait_healthy = lambda name, **kw: ("healthy", "running", "healthy")
    c._rollback_to_old = lambda name, old: rolled.append((name, old)) or True
    with contextlib.redirect_stdout(io.StringIO()):
        try:
            ok, msg = c._update_standalone("web", "nginx:1.26")
        except Exception as e:                              # noqa: BLE001
            return None, f"{type(e).__name__}: {e}", bool(rolled)
    return ok, str(msg), bool(rolled)


OLD, NEW = "sha256:" + "a" * 64, "sha256:" + "b" * 64
_ok, _msg, _rolled = standalone_update(pulled=NEW, running=OLD)
checks["#35: still on the old image after the recreate is a failure"] = (
    _ok is False)
checks["…that says so, with both IDs"] = (
    "still running the old one" in _msg and OLD[:19] in _msg
    and NEW[:19] in _msg)
checks["…and the old container is put back"] = _rolled
_ok, _msg, _rolled = standalone_update(pulled=NEW, running=NEW)
checks["on the new image the same update is an OK, nothing rolled back"] = (
    _ok is True and not _rolled)
_ok, _msg, _rolled = standalone_update(pulled=NEW, running="")
checks["an ID that cannot be read fails nothing (fail open)"] = (
    _ok is True and not _rolled)

# ── A90: the last check before a link becomes an href ────────────────

_cfg = types.SimpleNamespace(language="en", web_port=8080)
_handler = None
try:
    _handler = web_ui.create_handler(_cfg, None, None, None)
except Exception as e:                                      # noqa: BLE001
    print(f"      → create_handler: {type(e).__name__}: {e}")
_t = lambda key, **kw: key                                   # noqa: E731
if _handler is not None:
    _h = _handler.__new__(_handler)
    for _bad in ("javascript:alert(document.cookie)",
                 "JaVaScRiPt:alert(1)", "data:text/html,<b>x</b>",
                 "vbscript:msgbox(1)"):
        checks[f"_link_anchor renders no link for {_bad.split(':')[0]}:"] = (
            _h._link_anchor(_t, _bad, "manual") == "")
    _good = _h._link_anchor(_t, "https://example.com/releases", "manual")
    checks["…while an https link becomes one anchor"] = (
        _good.count("<a ") == 1
        and 'href="https://example.com/releases"' in _good
        and 'rel="noopener noreferrer"' in _good)
    checks["…and an empty one is no link either"] = (
        _h._link_anchor(_t, "", "manual") == "")
else:
    checks["the Web UI handler can be built"] = False

shutil.rmtree(_TMP, ignore_errors=True)
bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
