#!/usr/bin/env python3
"""A state file is checked when it is read, entry by entry.

Every state file is a file a person can edit, and a backup can carry
anything into it. Until 29.11.2026 the store handed out whatever it
found. Measured on e2844b8:

* `container_links.json` edited to `javascript:alert(1)`: `get_link`
  and the link resolver returned it as the container's manual link,
  and Telegram's /changelog put it in its reply. Every write path checks
  a link with `is_safe_link`; the read did not.
* An update window that is not an object (`"garbage"`) or whose
  weekdays are a number (`5`): `is_window_open` raised. It is called
  inside the auto-update selection for all containers at once, so one
  container's damaged window stopped the auto-updates of every other
  container on that host.
* A note that is an object, a group that is a string, a pin list with a
  number in it: handed out as they were; the multi-host view raised on
  the number (`int.partition`).

What holds now: links that `is_safe_link` refuses are not handed out;
notes are strings; groups are objects with a list of names; list
entries are names; and a window that cannot be read counts as CLOSED —
a restriction someone set must not turn into "every day", the same rule
`is_window_open` already had for unreadable weekdays. Each of these is
said in the log, once per entry, not on every read.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import types
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "app"))

from container_store import ContainerStore, HostScopedStore  # noqa: E402
import update_window  # noqa: E402

checks = {}


def _try(fn, *a, **kw):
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


def _put(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)


work = tempfile.mkdtemp(prefix="ds-loadcheck-")
st = _store(work)

# ── links ─────────────────────────────────────────────────────────────
_put(st.links_file, {"web": "javascript:alert(1)",
                     "nas/web": "JavaScript:alert(2)",
                     "db": "https://github.com/postgres/postgres",
                     "odd": {"href": "https://x.example"}})
r, err, said = _try(st.get_link, "web")
checks["a hand-planted javascript: link is not handed out"] = (
    err is None and r == "")
checks["…and the log says it was left out"] = (
    "container_links.json" in said or "links.json" in said)
r, err, _ = _try(st.get_links)
checks["get_links holds only the safe ones"] = (
    err is None and r == {"db": "https://github.com/postgres/postgres"})
r, err, _ = _try(HostScopedStore(st, "nas").get_link, "web")
checks["…on another host's view too"] = err is None and r == ""
r, err, _ = _try(st.get_link, "db")
checks["a safe link still comes back as it is"] = (
    r == "https://github.com/postgres/postgres")
_r, _e, said_again = _try(st.get_link, "web")
checks["…and the refusal is said once, not on every read"] = (
    "javascript" not in said_again.lower() and "left out" not in said_again)

from link_resolver import LinkResolver  # noqa: E402

lr = LinkResolver(st, types.SimpleNamespace())
lr.label_link = lambda name, reader: ""
lr.container_source_url = lambda name, checker=None: ("", "none")
r, err, _ = _try(lr.resolve_link_with_kind, "web", image="", checker=object())
checks["the link resolver does not offer it as the manual link"] = (
    err is None and r == ("", "none"))

# ── notes, groups, lists ─────────────────────────────────────────────
_put(st.notes_file, {"a": "backups at 3", "b": {"evil": 1}, "c": 5})
r, err, _ = _try(st.get_notes)
checks["notes that are not text are left out"] = (
    err is None and r == {"a": "backups at 3"})
r, err, _ = _try(st.get_note, "b")
checks["…get_note of one of them is empty"] = err is None and r == ""

_put(st.groups_file, {"g1": {"name": "media", "containers": ["plex", 7]},
                      "g2": "garbage",
                      "g3": {"name": "x", "containers": "plex"}})
r, err, _ = _try(st.get_groups)
checks["a group that is not an object is left out"] = (
    err is None and r is not None and "g2" not in r)
checks["…members that are not names are left out"] = (
    r is not None and r.get("g1", {}).get("containers") == ["plex"])
checks["…a member list that is not a list reads as empty"] = (
    r is not None and r.get("g3", {}).get("containers") == [])
r, err, _ = _try(HostScopedStore(st, "local").get_groups)
checks["the per-host view of those groups does not raise"] = err is None

_put(st.pinned_file, ["db", 42, None, "nas/web"])
r, err, _ = _try(st.get_pinned)
checks["a pin list with a number in it hands out the names"] = (
    err is None and r == ["db", "nas/web"])
r, err, _ = _try(HostScopedStore(st, "nas").get_pinned)
checks["…the multi-host view of it does not raise"] = (
    err is None and r == ["web"])
r, err, _ = _try(st.is_pinned, "db")
checks["…and db is still pinned"] = err is None and r is True

# ── update windows ───────────────────────────────────────────────────
monday_3am = datetime(2026, 11, 30, 3, 0)
for label, window in (("a string", "garbage"),
                      ("a list", ["02:00", "04:00"]),
                      ("a number", 5)):
    r, err, _ = _try(update_window.is_window_open, window, monday_3am)
    checks[f"a window that is {label}: closed, no exception"] = (
        err is None and r is False)
r, err, said = _try(update_window.is_window_open,
                    {"start": "02:00", "end": "04:00", "weekdays": 5},
                    monday_3am)
checks["weekdays that are a number: closed, no exception"] = (
    err is None and r is False)
checks["…and the log says the window could not be read"] = (
    "cannot be read" in said)
r, err, _ = _try(update_window.is_window_open,
                 {"start": "02:00", "end": "04:00", "weekdays": [0]},
                 monday_3am)
checks["a readable window that is open still says open"] = r is True
r, err, _ = _try(update_window.is_window_open,
                 {"start": "02:00", "end": "04:00", "weekdays": [1]},
                 monday_3am)
checks["…and one that is shut still says shut"] = r is False
r, err, _ = _try(update_window.is_window_open, None, monday_3am)
checks["no window at all: open, as before"] = r is True

# One damaged window among several: the other containers' auto-updates
# are still chosen. Through the real selection in the Telegram bot.
import telegram_bot  # noqa: E402

st2 = _store(tempfile.mkdtemp(prefix="ds-loadcheck-"))
st2.save_autoupdate(["web", "db"])
_put(st2.update_windows_file, {"db": "garbage"})
picked = []


class _Stop(Exception):
    pass


class _Engine:
    """The update lock is where the selection ends; stop there."""

    def claim_update(self):
        raise _Stop()


bot = telegram_bot.TelegramBot.__new__(telegram_bot.TelegramBot)
bot.config = types.SimpleNamespace(language="en", auto_update_all=False,
                                   debug=False)
bot.store = st2
bot.hosts = None
bot.audit = None
bot.engine = _Engine()
# What passed the window split: the policy gate is asked about exactly
# those, one by one, and lets them all through.
bot._policy_decision = lambda u, checker: picked.append(u["name"]) or None
bot._age_decision = lambda u, checker: None


def _select():
    try:
        bot.handle_autoupdates([{"name": "web", "image": "w:1"},
                                {"name": "db", "image": "d:1"}], None)
    except _Stop:
        return "stopped at the lock"


r, err, said = _try(_select)
checks["one damaged window does not stop the other auto-updates"] = (
    err is None and r == "stopped at the lock" and picked == ["web"])
checks["…the damaged one is held back, not updated"] = "db" not in picked

sys.exit(__import__("webprobe").report(checks))
