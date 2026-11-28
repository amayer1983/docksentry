#!/usr/bin/env python3
"""The start says so when the Web UI or the Telegram bot is open to anyone.

The lock's own line (522b16e, an instance configured before and without
a password) stays, and the new Web UI line must not double it. With
CHAT_ID a group and TELEGRAM_ALLOWED_USERS empty every member of the
group may send commands; that is documented, and now said at the start
as well.

What holds:

  * no password and not locked: one line, naming the port and where to
    set a password;
  * locked: only the lock's own line, as before;
  * a password set: neither;
  * Telegram with a group CHAT_ID and no allowed users: one line naming
    TELEGRAM_ALLOWED_USERS; a private chat, or a list, says nothing;
    main.py prints it at the start.

`WebUI.start` is driven with the socket and the thread stood in, the
way test_web_locked_hint.py does it.
"""

import ast
import contextlib
import io
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import webprobe as w  # noqa: E402
import web_ui  # noqa: E402

MAIN = os.path.join(os.path.dirname(__file__), "..", "app", "main.py")

checks = {}


def startup_log(cfg, port=8765):
    class _Server:
        def __init__(self, *a, **k):
            pass

        def serve_forever(self):
            pass

    real = web_ui._QuietHTTPServer
    web_ui._QuietHTTPServer = _Server
    out = io.StringIO()
    try:
        ui = web_ui.WebUI(cfg, checker=None,
                          bot=types.SimpleNamespace(t=None), store=None,
                          port=port)
        with contextlib.redirect_stdout(out):
            ui.start()
    except Exception as e:                                  # noqa: BLE001
        return f"RAISED {type(e).__name__}: {e}"
    finally:
        web_ui._QuietHTTPServer = real
    return out.getvalue()


def open_lines(log):
    return [ln for ln in log.splitlines()
            if "no password" in ln.lower() and "locked" not in ln.lower()]


log = startup_log(w.real_config(saved_once=False))
lines = open_lines(log)
checks["a first run without a password says so at the start, once"] = (
    len(lines) == 1)
checks["…naming the port"] = bool(lines) and "8765" in lines[0]
checks["…and where a password is set"] = (
    bool(lines) and "Settings" in lines[0] and "wizard" in lines[0])
if len(lines) != 1:
    print(f"      → start printed: {log!r}")

log = startup_log(w.real_config(saved_once=True))
checks["a locked instance prints only the lock's line"] = (
    "locked" in log.lower() and not open_lines(log))

log = startup_log(w.real_config(password="hunter2"))
checks["with a password set, neither"] = (
    not open_lines(log) and "locked" not in log.lower())

# ── Telegram ─────────────────────────────────────────────────────────
import main as _main  # noqa: E402

warn = getattr(_main, "open_group_warning", None)


def tg(chat_id, allowed=(), token="123:abc", switch=True):
    cfg = types.SimpleNamespace(bot_token=token, chat_id=chat_id,
                                telegram_allowed_users=list(allowed),
                                channel_telegram_enabled=switch)
    try:
        return warn(cfg) if warn else "\0missing"
    except Exception as e:                                  # noqa: BLE001
        return f"\0RAISED {type(e).__name__}: {e}"


said = tg("-1001234567890")
checks["Telegram: a group CHAT_ID without allowed users is said at the "
       "start"] = (bool(said) and "\0" not in said
                   and "TELEGRAM_ALLOWED_USERS" in said)
checks["…not with a list of allowed users"] = tg("-1001234567890",
                                                 ["42"]) == ""
checks["…not for a private chat"] = tg("12345678") == ""
checks["…not when Telegram is not configured"] = (
    tg("-100123", token="") == "")
checks["…nor switched off"] = tg("-100123", switch=False) == ""


def _is_warning_call(node):
    return (isinstance(node, ast.Call)
            and getattr(node.func, "id", getattr(node.func, "attr", ""))
            == "open_group_warning")


def main_calls_it():
    """main() prints what `open_group_warning` returns: directly, or
    through the one name it was assigned to."""
    tree = ast.parse(open(MAIN, encoding="utf-8").read())
    for node in ast.walk(tree):
        if not (isinstance(node, ast.FunctionDef) and node.name == "main"):
            continue
        names = {t.id for sub in ast.walk(node)
                 if isinstance(sub, ast.Assign) and _is_warning_call(sub.value)
                 for t in sub.targets if isinstance(t, ast.Name)}
        for sub in ast.walk(node):
            if not (isinstance(sub, ast.Call)
                    and getattr(sub.func, "id", "") == "print" and sub.args):
                continue
            arg = sub.args[0]
            if _is_warning_call(arg) or (isinstance(arg, ast.Name)
                                         and arg.id in names):
                return True
    return False


checks["…and main.py prints it at the start"] = main_calls_it()

sys.exit(w.report(checks))
