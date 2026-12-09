#!/usr/bin/env python3
"""An allow list without a usable entry lets nobody in, in both bots.

settings.json is a file a person can edit and a restore can fill. A load
leaves a damaged allow list as saved (config.ACCESS_KEYS), so the gates
see None, {}, 0, False, 12345, true, "" or [""] — and used to read most
of those as "not configured": Telegram let everyone in on None/{}/0/
False/[""], Discord on None/{}/0/False, and 12345 / true raised a
TypeError in both. Now all of them refuse everybody with one log line,
and only an empty list (nothing configured) keeps meaning "everyone".
"""
import io
import os
import sys
import types
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import telegram_bot  # noqa: E402
from discord_bot import DiscordBot  # noqa: E402
from i18n import get_translator  # noqa: E402

checks = {}

BAD = [("None", None), ("{}", {}), ("0", 0), ("False", False),
       ("12345", 12345), ("true", True), ('""', ""), ('[""]', [""]),
       ('["", " "]', ["", " "]), ("[None]", [None]),
       ("[{'id': 1}]", [{"id": 1}])]


def tg(allowed):
    b = telegram_bot.TelegramBot.__new__(telegram_bot.TelegramBot)
    b.config = types.SimpleNamespace(
        chat_id="-52123456", telegram_allowed_users=allowed, debug=False,
        bot_token="123:abc", bot_label="", telegram_topic_id=None)
    b.t = get_translator("en")
    b.calls = []
    return b


def tg_auth(allowed, user="9999"):
    b = tg(allowed)
    out = io.StringIO()
    try:
        with redirect_stdout(out):
            ok = b._check_auth("-52123456", user)
            ok2 = b._check_auth("-52123456", user)
    except Exception as e:  # a crash is a failure, not a refusal
        return f"raised {type(e).__name__}", ""
    return (ok, ok2), out.getvalue()


def dc(allowed):
    logs = []
    cfg = types.SimpleNamespace(
        discord_bot_token="t", discord_app_id="app", discord_guild_id="g",
        pending_file="", discord_allowed_users=allowed, debug=False)
    b = DiscordBot(cfg, None, types.SimpleNamespace(update_running=False),
                   log=logs.append)
    return b, logs


def dc_auth(allowed, user="9999"):
    b, logs = dc(allowed)
    data = {"guild_id": "g", "type": 2, "member": {"user": {"id": user}},
            "data": {"name": "hosts"}}
    try:
        return (b._authorized(data), b._authorized(data)), logs
    except Exception as e:
        return f"raised {type(e).__name__}", logs


for label, val in BAD:
    r, out = tg_auth(val)
    checks[f"telegram {label}: nobody is let in"] = r == (False, False)
    checks[f"telegram {label}: one log line says why"] = (
        out.count("nobody is let in") == 1)
    r, logs = dc_auth(val)
    checks[f"discord {label}: nobody is let in"] = r == (False, False)
    checks[f"discord {label}: one log line says why"] = (
        len([l for l in logs if "nobody is let in" in l]) == 1)
    # The way out the log names is the button on the Connections page
    # (B4b), not "clear it": a blank field there changes nothing.
    checks[f"telegram {label}: the log points to the button"] = (
        "Clear list (allow everyone)" in out and "clear it" not in out)
    checks[f"discord {label}: the log points to the button"] = (
        any("Clear list (allow everyone)" in l for l in logs)
        and not any("clear it" in l for l in logs))

# what is not configured keeps meaning everyone
r, _ = tg_auth([])
checks["telegram []: not configured, everyone in the chat"] = r == (True, True)
r, _ = dc_auth([])
checks["discord []: not configured, everyone on the server"] = r == (True, True)

# a real list still restricts, blanks beside names are no entry
for allowed, user, want in ((["1111"], "1111", True), (["1111"], "9", False),
                            ([1111], "1111", True),
                            (["", "1111"], "1111", True),
                            (["", "1111"], "9", False)):
    r, _ = tg_auth(allowed, user)
    checks[f"telegram {allowed} user {user}"] = r == (want, want)
    r, _ = dc_auth(allowed, user)
    checks[f"discord {allowed} user {user}"] = r == (want, want)

import config as _c  # noqa: E402
import main as _m  # noqa: E402
for label, val in BAD:
    cfg = types.SimpleNamespace(bot_token="1:x", chat_id="-100",
                                telegram_allowed_users=val)
    checks[f"start: no open-group warning for {label}"] = (
        _m.open_group_warning(cfg) == "")
checks["start: open-group warning for []"] = _m.open_group_warning(
    types.SimpleNamespace(bot_token="1:x", chat_id="-100",
                          telegram_allowed_users=[])) != ""
# A real load over a settings.json: empty text is no usable entry either
# and must reach the gates as it was saved, not as the [] a comma split
# makes of it (which means everyone).
import json  # noqa: E402
import tempfile  # noqa: E402
for k_ in ("TELEGRAM_ALLOWED_USERS", "DISCORD_ALLOWED_USERS"):
    os.environ.pop(k_, None)


def loaded(saved):
    d = tempfile.mkdtemp()
    os.environ["DATA_DIR"] = d
    with open(os.path.join(d, "settings.json"), "w") as f:
        json.dump({"telegram_allowed_users": saved,
                   "discord_allowed_users": saved}, f)
    with redirect_stdout(io.StringIO()):
        c = _c.Config.from_env()
    return (_c.allow_list(c.telegram_allowed_users)[0],
            _c.allow_list(c.discord_allowed_users)[0])


for saved in ("", "   ", " , "):
    checks[f"load of saved text {saved!r}: nobody, both bots"] = (
        loaded(saved) == ([], []))
checks["load of saved text '1, 2': a list of two"] = (
    loaded("1, 2") == (["1", "2"], ["1", "2"]))
checks["load of a saved []: everyone"] = loaded([]) == (None, None)

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
