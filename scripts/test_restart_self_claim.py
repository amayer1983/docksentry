#!/usr/bin/env python3
"""Restarting Docksentry itself says no while an update holds a claim.

Three entrances go down on purpose: Telegram's bare /restart, its
restart_self button and Discord's bare /restart. Going down cuts a
scheduled pass, a batch or a restart of dependents at whatever daemon
call it is in, and until now all three went down with a whole claim held,
with a keyed one and with none. They answer with the lifecycle sentence
(`lifecycle_busy`) now, after the helper-watch check, and go down as
before when nothing is claimed.

Driven on the real `HostLocks`: no claim, a whole claim, a keyed claim on
one host. What is counted is whether `go_down` ran and what was said.

Exits non-zero on any failure.
"""
import json
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import discord_bot                                           # noqa: E402
import selfrestart                                           # noqa: E402
import telegram_bot                                          # noqa: E402
from update_engine import HostLocks                          # noqa: E402

checks = {}


class Engine:
    def __init__(self):
        self._update_lock = HostLocks()

    @property
    def update_running(self):
        return self._update_lock.locked()


class Backend:
    def run(self, args, timeout=None):
        return types.SimpleNamespace(returncode=0, stdout="unless-stopped",
                                     stderr="")


CHECKER = types.SimpleNamespace(_own_container_name=lambda: "docksentry")
CFG = types.SimpleNamespace(
    bot_token="1:x", chat_id="-100", telegram_allowed_users=[], debug=False,
    bot_label="", telegram_topic_id=None, data_dir="/tmp",
    settings_file="/tmp/nope.json", language="en",
    restart_request_file=os.path.join(
        __import__("tempfile").mkdtemp(prefix="ds-rsc-"), "restart.json"))

downs = []
selfrestart.go_down = lambda delay=1.5: downs.append(1)
selfrestart.selfupdate_watching = lambda *a, **k: False


def tg(engine):
    b = telegram_bot.TelegramBot.__new__(telegram_bot.TelegramBot)
    b.config, b.backend, b.checker, b.engine = CFG, Backend(), CHECKER, engine
    b.sent, b.answers, b.removed = [], [], []
    b.send_message = lambda text, reply_markup=None, **kw: b.sent.append(text)
    b.answer_callback = lambda cid, text="", **kw: b.answers.append(text)
    b.remove_buttons = lambda *a, **k: b.removed.append(a)
    b.t = lambda key, **kw: key + (" " + json.dumps(kw, sort_keys=True)
                                   if kw else "")
    return b


class _DC(discord_bot.DiscordBot):
    def t(self, key, **kw):
        return key + (" " + json.dumps(kw, sort_keys=True) if kw else "")


def dc(engine):
    b = _DC.__new__(_DC)
    b.config, b.checker, b.engine = CFG, CHECKER, engine
    b._backend_for = lambda host: Backend()
    return b


def whole():
    e = Engine()
    e._update_lock.acquire(blocking=False)
    return e


def keyed():
    e = Engine()
    assert e._update_lock.try_hosts(["nas"])
    return e


for label, make, held in (("no claim", Engine, False),
                          ("a whole claim", whole, True),
                          ("a claim on one host", keyed, True)):
    # Telegram command
    del downs[:]
    b = tg(make())
    r = b.restart_self(CHECKER)
    checks[f"Telegram /restart, {label}: " + ("refused" if held else "goes down")] = (
        (not downs and r is False) if held else (len(downs) == 1 and r is True))
    if held:
        checks[f"Telegram /restart, {label}: says the lifecycle sentence"] = any(
            s.startswith("lifecycle_busy") for s in b.sent)
        checks[f"Telegram /restart, {label}: does not say it is restarting"] = not any(
            "restart_going_down" in s for s in b.sent)
    # Telegram button
    del downs[:]
    b = tg(make())
    b._cb_restart_self({"id": "c1"}, "restart_self", 1, 5, 6, CHECKER, None)
    checks[f"Telegram button, {label}: " + ("refused" if held else "goes down")] = (
        (not downs) if held else (len(downs) == 1))
    if held:
        checks[f"Telegram button, {label}: buttons stay for a second try"] = (
            not b.removed)
        checks[f"Telegram button, {label}: says the lifecycle sentence"] = any(
            s.startswith("lifecycle_busy") for s in b.sent)
    # Discord command
    del downs[:]
    b = dc(make())
    b._shutdown_after_answer = False
    said = b._cmd_restart_self()
    if held:
        checks[f"Discord /restart, {label}: refused with the lifecycle sentence"] = (
            said.startswith("lifecycle_busy")
            and not b._shutdown_after_answer)
    else:
        checks[f"Discord /restart, {label}: arms the shutdown"] = (
            b._shutdown_after_answer is True
            and not said.startswith("lifecycle_busy"))

# the helper-watch check stays first
selfrestart.selfupdate_watching = lambda *a, **k: True
b = tg(whole())
b.restart_self(CHECKER)
checks["with a helper still watching, that sentence comes, not the busy one"] = (
    any("restart_selfupdate_watching" in s for s in b.sent)
    and not any("lifecycle_busy" in s for s in b.sent))
b = dc(whole())
checks["…also on Discord"] = (
    b._cmd_restart_self().startswith("restart_selfupdate_watching"))


def main():
    for k, v in checks.items():
        print(("  ✅" if v else "  ❌"), k)
    if not all(checks.values()):
        print("FAIL")
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
