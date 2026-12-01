#!/usr/bin/env python3
"""One set of rules for every "are you sure?" button (core split, K4).

`/stop` and a dropped backup file on Telegram, `/stop`, `/updateall` and a
restore on Discord all ask first and act on the press. Each chat had its
own copy of how: a token, a deadline, a check that the person pressing
is the person who asked, single use. The copies drifted more than once
(Telegram's stop had no deadline and no owner until 11.10.2026, its
restore neither), so the rules are `app/confirm.py` now and both chats
call it.

What the chats do with a press is held elsewhere and was not touched:
the Telegram callback matrix (T3) and the Discord matrix (T4) drive every
button through the real dispatch, test_stop_confirms and
test_restore_parity the flows around them. Their output is byte for byte
what it was before this split.

This file holds the rules themselves, driven with hand values (the clock
is passed in), and that neither chat keeps a private copy of them.
"""
import os
import re
import sys

import srcslice

APP = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, APP)

checks = {}


def _try(label, fn):
    """Run one group of checks; a raise is a red check, not a traceback."""
    try:
        fn()
    except Exception as e:                       # noqa: BLE001
        checks[f"{label} (raised {type(e).__name__}: {e})"] = False


try:
    import confirm
except Exception as e:                           # noqa: BLE001
    confirm = None
    checks[f"app/confirm.py imports (raised {type(e).__name__})"] = False

T0 = 1_000_000.0


def offers():
    t = {}
    a = confirm.offer(t, {"action": "stop", "params": {"x": 1}}, "alice", T0)
    b = confirm.offer(t, {"action": "updateall", "params": {}}, "bob", T0)
    checks["a token is hex, two bytes per character asked for"] = (
        re.fullmatch(r"[0-9a-f]{16}", a or "") is not None
        and re.fullmatch(r"[0-9a-f]{12}",
                         confirm.offer({}, {}, "x", T0, nbytes=6)) is not None)
    checks["two questions get two tokens"] = a != b and set(t) == {a, b}
    checks["the record keeps what was asked, who asked and when"] = (
        t.get(a) == {"action": "stop", "params": {"x": 1},
                     "user": "alice", "created": T0})
    given = {"action": "restore", "params": {}}
    c = confirm.offer(t, given, "carol", T0)
    checks["…and the caller's record is copied, not kept"] = (
        t.get(c) is not None and t[c] is not given
        and given == {"action": "restore", "params": {}})

    # Several open questions (Discord): a new one sweeps out the expired.
    t = {"old": {"user": "a", "created": T0 - confirm.TTL - 1},
         "edge": {"user": "a", "created": T0 - confirm.TTL},
         "young": {"user": "a", "created": T0 - 5}}
    n = confirm.offer(t, {}, "a", T0)
    checks["a new question drops the expired ones first"] = "old" not in t
    checks["…and keeps every one still in time, the last second included"] = (
        {"edge", "young", n} <= set(t))
    t = {"old": {"user": "a", "created": T0 - 120}}
    confirm.offer(t, {}, "a", T0, ttl=60)
    checks["…by the deadline the caller gives"] = "old" not in t

    # One question at a time (Telegram): the newest replaces the rest.
    t = {"monday": {"user": "a", "created": T0 - 5}}
    n = confirm.offer(t, {"arg": "web"}, "a", T0, single=True)
    checks["`single`: the newest question replaces every earlier one"] = (
        list(t) == [n])


def deadline():
    ttl = confirm.TTL
    checks["the deadline is 15 minutes"] = ttl == 15 * 60
    checks["a question is answerable up to its deadline"] = (
        confirm.expired({"created": T0}, T0 + ttl) is False)
    checks["…and not a second past it"] = (
        confirm.expired({"created": T0}, T0 + ttl + 1) is True)
    checks["…and expired() by the deadline the caller gives"] = (
        confirm.expired({"created": T0}, T0 + 61, ttl=60) is True
        and confirm.expired({"created": T0}, T0 + 60, ttl=60) is False)
    checks["a record without a time is long gone"] = (
        confirm.expired({}, T0) is True and confirm.expired(None, T0) is True)
    t = {"old": {"created": T0 - ttl - 1}, "new": {"created": T0},
         "none": None}
    confirm.sweep(t, T0)
    checks["the sweep drops what is past its deadline and keeps the rest"] = (
        set(t) == {"new"})


def owner():
    o = confirm.owned_by
    checks["the asker is the owner"] = o({"user": "7"}, "7") is True
    checks["somebody else is not"] = o({"user": "7"}, "8") is False
    checks["fail closed: a press nobody can attribute is nobody's"] = (
        o({"user": "7"}, None) is False and o({"user": "7"}, "") is False)
    checks["…and a question nobody asked belongs to nobody"] = (
        o({"user": ""}, "7") is False and o({}, "7") is False)
    checks["…not even to a press nobody can attribute"] = (
        o({"user": None}, None) is False and o({"user": ""}, "") is False
        and o({}, None) is False)


def gate():
    rec = {"action": "stop", "user": "7", "created": T0}
    t = {"tok": dict(rec)}
    checks["gate: an unknown token is gone"] = (
        confirm.gate(t, "nope", "7") == (confirm.GONE, None))
    checks["gate: a token pressed as another action is gone"] = (
        confirm.gate(t, "tok", "7", action="updateall")
        == (confirm.GONE, None))
    checks["gate: …and the same action is not"] = (
        confirm.gate(t, "tok", "7", action="stop")[0] == confirm.CLAIMED)
    checks["gate: somebody else's press is refused"] = (
        confirm.gate(t, "tok", "8")[0] == confirm.NOT_YOURS)
    checks["gate: the owner may go on"] = (
        confirm.gate(t, "tok", "7") == (confirm.CLAIMED, t.get("tok")))
    checks["gate: and it changes nothing"] = t == {"tok": rec}


def claim():
    c = confirm.claim
    rec = {"action": "stop", "user": "7", "created": T0}
    t = {"tok": dict(rec)}
    v, r = c(t, "tok", "8", T0)
    checks["claim: somebody else's press is refused"] = v == confirm.NOT_YOURS
    checks["…and leaves the question for its owner"] = "tok" in t
    v, r = c(t, "tok", "7", T0 + 10)
    checks["claim: the owner's press in time gets the record"] = (
        v == confirm.CLAIMED and r == rec)
    checks["…and spends the token"] = "tok" not in t
    checks["claim: a second press of the same token is gone"] = (
        c(t, "tok", "7", T0 + 11) == (confirm.GONE, None))

    t = {"tok": dict(rec)}
    checks["claim: the owner's press past the deadline is gone"] = (
        c(t, "tok", "7", T0 + confirm.TTL + 1) == (confirm.GONE, None))
    checks["…and the expired question is dropped"] = "tok" not in t
    t = {"tok": dict(rec)}
    checks["claim: up to the deadline it still works"] = (
        c(t, "tok", "7", T0 + confirm.TTL)[0] == confirm.CLAIMED)
    t = {"tok": dict(rec)}
    checks["claim: …by the deadline the caller gives"] = (
        c(t, "tok", "7", T0 + 61, ttl=60) == (confirm.GONE, None))

    # The order: the asker before the deadline, as both chats had it.
    t = {"tok": dict(rec)}
    checks["claim: somebody else on an expired question hears 'not yours'"] = (
        c(t, "tok", "8", T0 + confirm.TTL + 1)[0] == confirm.NOT_YOURS
        and "tok" in t)
    t = {"tok": dict(rec)}
    checks["claim: a token pressed as another action is gone"] = (
        c(t, "tok", "7", T0, action="updateall") == (confirm.GONE, None))
    checks["…and stays for the button it was issued for"] = (
        "tok" in t and c(t, "tok", "7", T0, action="stop")[0]
        == confirm.CLAIMED)


# What each chat asks of the rules, driven through its own offer: Telegram
# keeps one stop and one restore question at a time, Discord several, and
# sweeps the expired ones when it asks a new one. A stand-in for the chat
# around it (sending, the file download), never for the offer.
def channels():
    import types
    from telegram_bot import TelegramBot
    from discord_bot import DiscordBot, CONFIRM_TTL

    bot = TelegramBot.__new__(TelegramBot)
    bot.t = lambda key, **kw: key
    bot.send_message = lambda *a, **kw: None
    question = types.SimpleNamespace(key="lifecycle_confirm_stop",
                                     params={})
    bot._offer_stop("web", "web", question, asker=7)
    monday = list(bot._pending_stops)
    bot._offer_stop("db", "db", question, asker=7)
    tuesday = list(bot._pending_stops)
    checks["Telegram: a second /stop question replaces the first"] = (
        len(monday) == 1 and len(tuesday) == 1 and monday != tuesday)
    rec = bot._pending_stops.get(tuesday[0]) if tuesday else None
    checks["…and the question names its asker as text, and what to stop"] = (
        rec is not None and rec.get("user") == "7"
        and rec.get("raw") == "db" and rec.get("arg") == "db")
    bot._offer_stop("web", "web", question)
    rec = next(iter(bot._pending_stops.values()), None)
    checks["…and one asked by nobody names nobody"] = (
        rec is not None and rec.get("user") == "")

    bot.config = types.SimpleNamespace(language="en", web_ui=False)
    bot._download_file = lambda fid: b'{"schema_version": 1}'
    doc = {"file_name": "backup.json", "file_size": 20, "file_id": "f"}
    bot._offer_restore(doc, asker=7)
    monday = list(bot._pending_restores)
    bot._offer_restore(doc, asker=7)
    tuesday = list(bot._pending_restores)
    checks["Telegram: a second backup file replaces the first question"] = (
        len(monday) == 1 and len(tuesday) == 1 and monday != tuesday)
    checks["…and the stop question is a table of its own"] = (
        len(bot._pending_stops) == 1)

    dbot = DiscordBot.__new__(DiscordBot)
    now = dbot._now()
    dbot._confirmations = {
        "old": {"action": "stop", "user": "u",
                "created": now - CONFIRM_TTL - 1},
        "young": {"action": "stop", "user": "u", "created": now - 5}}
    data = {"member": {"user": {"id": "u"}}, "token": "itok"}
    a = dbot._new_confirmation("stop", {"names": ["web"]}, data)
    b = dbot._new_confirmation("updateall", {}, data)
    checks["Discord: several questions stay open at once"] = (
        {"young", a, b} <= set(dbot._confirmations) and a != b)
    checks["…and a new one sweeps out the expired"] = (
        "old" not in dbot._confirmations)
    rec = dbot._confirmations.get(a)
    checks["…and the question keeps its action, asker and message"] = (
        rec is not None and rec.get("action") == "stop"
        and rec.get("params") == {"names": ["web"]}
        and rec.get("user") == "u" and rec.get("origin") == "itok")


# Neither chat keeps its own copy of the rules. Read off the methods
# that ask and answer, not the files: the rest of each file is free to
# use tokens or clocks for other things.
SITES = {
    "telegram_bot": ("TelegramBot", ["_offer_stop", "_offer_restore",
                                     "_cb_stop_go", "_cb_restore_go",
                                     "_do_restore", "_sweep_restores"]),
    "discord_bot": ("DiscordBot", ["_new_confirmation", "_on_component"]),
}
COPIES = {
    "makes no token of its own": re.compile(r"token_hex|token_urlsafe"),
    "does no deadline arithmetic of its own": re.compile(
        r"\[\s*[\"']created[\"']\s*\]|\.get\(\s*[\"']created[\"']"),
    "compares no asker of its own": re.compile(
        r"!=\s*user_id|user_id\s*!=|who\s*!=|!=\s*who|"
        r"\[\s*[\"']user[\"']\s*\]\s*!="),
}


def no_copies():
    for mod, (cls, methods) in SITES.items():
        owner = getattr(__import__(mod), cls)
        for m in methods:
            src = srcslice.method_source(owner, m, label=f"{mod}.{m}")
            checks[f"{cls}.{m} asks `confirm`"] = (
                src is not None and "confirm." in src)
            for what, rx in COPIES.items():
                checks[f"{cls}.{m} {what}"] = (
                    src is not None and rx.search(src) is None)
    import telegram_bot
    import discord_bot
    core = getattr(confirm, "TTL", None)
    checks["Telegram's deadline is the core's"] = (
        core is not None
        and telegram_bot.TelegramBot.STOP_CONFIRM_TTL == core)
    checks["Discord's deadline is the core's"] = (
        core is not None and discord_bot.CONFIRM_TTL == core)


# Every group runs even when the module is missing, so a tree without
# it reads as red checks with names, not as one import error.
for label, fn in (("offer", offers), ("deadline", deadline),
                  ("owner", owner), ("gate", gate), ("claim", claim),
                  ("channels", channels), ("no private copies", no_copies)):
    _try(label, fn)

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
