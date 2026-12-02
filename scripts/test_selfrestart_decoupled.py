#!/usr/bin/env python3
"""Going down on purpose lives in the core, not on a front end (#63).

Fourth step of the core extraction. `selfrestart.policy` / `record_request`
/ `go_down` were `TelegramBot._restart_policy` and `restart_self`, and
Discord borrowed both — where they never worked at all.

`_restart_policy(checker=None)` fell back to `self.checker`. The Telegram
bot has no such attribute, Discord called it with no argument, so the
answer was always ("", "I cannot tell which container I am.") and every
bare /restart on Discord refused — then advised adding a restart policy
the container almost certainly already had. Measured before the fix, on
a bot whose daemon reports `unless-stopped`.

That one is worth naming precisely because the borrow guard could not
catch it: `_restart_policy` EXISTS on TelegramBot and is callable, so a
scan for missing names sees nothing wrong. What was missing was the state
the borrowed method needed. A borrowed method is not just a name — it is
a name plus the instance it grew on, and only the extraction fixes that.
"""
import os
import sys
import types

import srcslice

APP = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, APP)

checks = {}

import selfrestart  # noqa: E402

for fn in ("policy", "record_request", "go_down"):
    checks[f"selfrestart.{fn} exists"] = callable(
        getattr(selfrestart, fn, None))

# ── the checker is required, not quietly defaulted ───────────────────
# The default WAS the bug: it hid that nobody had one to give.
import inspect  # noqa: E402
_params = inspect.signature(selfrestart.policy).parameters
checks["policy() demands a checker rather than defaulting"] = (
    "checker" in _params
    and _params["checker"].default is inspect.Parameter.empty
    and _params["backend"].default is inspect.Parameter.empty)

# ── the front ends own the words, the core owns the mechanism ────────
tsrc = open(os.path.join(APP, "telegram_bot.py"), encoding="utf-8").read()
checks["telegram_bot no longer defines the policy check"] = (
    "def _restart_policy" not in tsrc)
tg = srcslice.section(tsrc, "    def restart_self(self", "\n    def ",
                      label="telegram_bot.py: restart_self")
checks["…and its restart_self is the adapter onto the core"] = (
    tg is not None
    and "selfrestart.policy(" in tg and "selfrestart.go_down()" in tg
    and "SIGTERM" not in tg)

dsrc = open(os.path.join(APP, "discord_bot.py"), encoding="utf-8").read()
dc = srcslice.section(dsrc, "    def _cmd_restart_self(self):", "\n    def ",
                      label="discord_bot.py: _cmd_restart_self")
dc_code = (None if dc is None else
           dc.split('"""')[2] if dc.count('"""') >= 2 else dc)
checks["Discord asks the core, with its own checker"] = (
    dc_code is not None
    and "selfrestart.policy(" in dc_code and "self.checker" in dc_code)
checks["…and stops borrowing the restart from the Telegram bot"] = (
    dc_code is not None
    and "bot._restart_policy" not in dc_code and "bot.restart_self" not in dc_code
    and "self.telegram" not in dc_code)

# ── the bug itself, pinned ───────────────────────────────────────────
class Checker:
    def __init__(self, name="docksentry"):
        self._name = name
    def _own_container_name(self):
        return self._name

class Daemon:
    """Answers `unless-stopped` — a container that WILL come back."""
    def __init__(self, out="unless-stopped\n", rc=0):
        self.out, self.rc = out, rc
    def run(self, args, timeout=None):
        return types.SimpleNamespace(returncode=self.rc, stdout=self.out,
                                     stderr="")

name, why = selfrestart.policy(Daemon(), Checker())
checks["a container that will come back is allowed to restart"] = (
    name == "unless-stopped" and why == "")

# What Discord got before the extraction: the same daemon, the same
# container — and a refusal, because the checker went missing on the way.
name_no_checker, why_no_checker = selfrestart.policy(Daemon(), None)
checks["…and without a checker it refuses, visibly"] = (
    name_no_checker == "" and "which container I am" in why_no_checker)

for policy_name in ("no", "none", "<no value>"):
    n, w = selfrestart.policy(Daemon(out=policy_name + "\n"), Checker())
    checks[f"a policy of {policy_name!r} means we stay up"] = (
        n == "" and policy_name in w)

n, w = selfrestart.policy(Daemon(rc=1), Checker())
checks["a daemon that will not answer counts as no"] = n == "" and bool(w)

class Boom:
    def run(self, args, timeout=None):
        raise RuntimeError("socket is gone")
n, w = selfrestart.policy(Boom(), Checker())
checks["…and so does a daemon that is not there"] = (
    n == "" and "would not answer" in w)

# ── the marker the next boot reads ───────────────────────────────────
# A directory of this run's own: the suite runs procedures side by side,
# and a fixed /tmp name let two runs delete each other's marker.
import tempfile  # noqa: E402
marker = os.path.join(tempfile.mkdtemp(prefix="ds-selfrestart-"), "restart.json")
cfg = types.SimpleNamespace(restart_request_file=marker)
ok = selfrestart.record_request(cfg, by="discord")
checks["the request is recorded for the next boot"] = ok and os.path.exists(marker)
import json  # noqa: E402
rec = json.load(open(marker))
checks["…with a timestamp the staleness rule can read"] = (
    isinstance(rec.get("ts"), (int, float)) and rec["ts"] > 0)
checks["…and it names which front end asked"] = rec.get("by") == "discord"
os.unlink(marker)
os.rmdir(os.path.dirname(marker))

checks["an unwritable marker does not stop the restart"] = (
    selfrestart.record_request(
        types.SimpleNamespace(restart_request_file="/nope/nope.json")) is False)

# ── not while a self-update still watches this start (F8 review) ─────
# The self-update helper watches the new container for up to 280 s and
# reads a restart as a restart loop: RestartCount goes up, and it rolls
# back an update that was fine, saying "did not stay up (restarted)".
# /restart works by exiting and letting the restart policy bring the
# same container back — that is exactly such a restart. So while the
# helper still watches, /restart says so and stays.
#
# Since 3610468 the daemon is asked first and the log decides only
# where it gives no answer. The Daemon stand-in below answers the
# helper's `State.Running` with "unless-stopped" (rc 0), which
# `helper_running` reads as no answer — so every check in this block
# covers the log's branch alone. A helper that runs, or is gone, is
# driven in test_selfupdate_window.py (pre-tag audit of 3.0, P31).
import shutil  # noqa: E402
import selfupdate  # noqa: E402
import telegram_bot  # noqa: E402
import discord_bot  # noqa: E402

_wdir = tempfile.mkdtemp(prefix="ds-selfrestart-watch-")


def _restart_both(log_text):
    """Telegram's restart_self and Discord's _cmd_restart_self, the real
    methods, with the helper log holding `log_text` (None: no log).
    [(went down, what was said)] for both."""
    hlog = os.path.join(_wdir, "selfupdate_helper.log")
    if os.path.exists(hlog):
        os.unlink(hlog)
    if log_text is not None:
        with open(hlog, "w", encoding="utf-8") as f:
            f.write(log_text)
    from i18n import get_translator
    t = get_translator("en")
    cfg = types.SimpleNamespace(
        language="en", selfupdate_helper_log=hlog,
        restart_request_file=os.path.join(_wdir, "restart_request.json"))
    downs, said = [], []
    real_down = selfrestart.go_down
    selfrestart.go_down = lambda *a, **k: downs.append(1)
    try:
        tg_self = types.SimpleNamespace(
            backend=Daemon(), config=cfg, t=t, send_message=said.append)
        telegram_bot.TelegramBot.restart_self(tg_self, Checker())
        tg = (bool(downs), " ".join(said))
        dc_self = types.SimpleNamespace(
            config=cfg, t=t, checker=Checker(),
            _backend_for=lambda host: Daemon())
        answer = discord_bot.DiscordBot._cmd_restart_self(dc_self)
        dc = (bool(getattr(dc_self, "_shutdown_after_answer", False)),
              answer or "")
    finally:
        selfrestart.go_down = real_down
    return tg, dc


try:
    for _front, (_down, _said) in zip(("Telegram", "Discord"), _restart_both(
            selfupdate.HELPER_WATCH_LINE + "\n")):
        checks[f"{_front}: /restart while the self-update helper watches "
               f"stays up"] = not _down
        checks[f"…{_front} says why, and to try again"] = (
            "self-update" in _said and "again" in _said)
    for _front, (_down, _said) in zip(("Telegram", "Discord"), _restart_both(
            selfupdate.HELPER_WATCH_LINE + "\n"
            + selfupdate.HELPER_KEPT_LINE + "\n")):
        checks[f"{_front}: once the helper kept the new version, /restart "
               f"goes down"] = _down
    for _front, (_down, _said) in zip(("Telegram", "Discord"),
                                      _restart_both(None)):
        checks[f"{_front}: without a helper log, /restart goes down"] = _down
finally:
    shutil.rmtree(_wdir, ignore_errors=True)

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
