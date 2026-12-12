#!/usr/bin/env python3
"""Who may press the buttons under a reply: the last 500, oldest out first.

Buttons under one person's typed command (`lifecycle:`, `restart_deps:`,
`restart_self`) answer to that person only. The table of who asked is
capped at 500 messages and the oldest goes first. Nothing checked either
half: with the cap removed, or with the newest dropped instead of the
oldest (so the freshest message is open to every allowed user), the
whole suite stayed green (rolled back by hand on 974813e). This drives
`_remember_owner` and `_button_refused`; the Telegram API is not
involved, `answer_callback` is a recorder.
"""
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
from telegram_bot import TelegramBot  # noqa: E402


def make():
    bot = TelegramBot.__new__(TelegramBot)
    bot.answered = []
    bot.answer_callback = lambda cid, text: bot.answered.append((cid, text))
    bot.t = lambda key, **kw: key
    return bot


def ok(mid):
    return {"result": {"message_id": mid}}


def main():
    checks = {}
    kept = TelegramBot._OWNERS_KEPT
    checks["the table is meant to hold 500"] = kept == 500

    bot = make()
    for mid in range(1, kept + 101):
        bot._remember_owner(ok(mid), 7 if mid % 2 else 8)
    owners = bot._button_owners
    checks["600 replies leave exactly 500 in the table"] = len(owners) == kept
    checks["…the newest 500 are the ones kept"] = (
        all(m in owners for m in range(101, kept + 101)))
    checks["…the oldest 100 are the ones dropped"] = (
        not any(m in owners for m in range(1, 101)))

    cb = {"id": "cb"}
    newest = kept + 100                                   # asked by user 8
    checks["the newest reply's buttons refuse somebody else"] = (
        bot._button_refused(cb, "lifecycle:stop:web", "7", newest) is True
        and bot.answered == [("cb", "chan_confirm_not_yours")])
    checks["…and open for the person who asked"] = (
        bot._button_refused(cb, "lifecycle:stop:web", "8", newest) is False)
    checks["a reply that fell out of the table is open, as before a restart"] = (
        bot._button_refused(cb, "lifecycle:stop:web", "8", 2) is False
        and bot._button_refused(cb, "lifecycle:stop:web", "7", 2) is False)
    checks["a broadcast button has no owner and is never refused"] = (
        bot._button_refused(cb, "update_all:abc", "7", newest) is False)

    # ── what is not noted ──────────────────────────────────────────
    other = make()
    other._remember_owner(ok(5), None)
    other._remember_owner(ok(5), 0)
    other._remember_owner(None, 7)
    other._remember_owner({"result": {}}, 7)
    other._remember_owner({"ok": False}, 7)
    checks["a message nobody asked for, or that did not go out, is not noted"] = (
        not getattr(other, "_button_owners", None))
    other._remember_owner(ok(6), 7)
    checks["…and one that did is, as a string"] = (
        dict(other._button_owners) == {6: "7"})

    failed = [k for k, v in checks.items() if not v]
    for k, v in checks.items():
        print(f"  {'PASS' if v else 'FAIL'} {k}")
    print("FAIL" if failed else "PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
