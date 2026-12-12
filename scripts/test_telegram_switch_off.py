#!/usr/bin/env python3
"""Telegram switched off on the Connections page means off: no polling,
no file uploads.

`test_channel_switch.py` held this with `tb.count("channel_telegram_enabled")
>= 2`, and the word stands in four places, so taking the check out of
`listen` or out of `send_document` left it green (rolled back by hand on
11.12.2026, 974813e, and the whole suite stayed green). This drives both
paths: `listen` runs and must make no API call at all, `send_document`
runs and must not reach `urlopen`.

Stand-ins: the Telegram API (`api_call`, `urlopen`) and the sleep. The
switch, `enabled` and the upload code are the real ones.
"""
import os
import sys
import threading
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import telegram_bot                      # noqa: E402
from telegram_bot import TelegramBot     # noqa: E402


def bot_with(on, polling=True):
    bot = TelegramBot.__new__(TelegramBot)
    bot.config = types.SimpleNamespace(
        bot_token="123:abc", chat_id="42", telegram_topic_id="",
        telegram_polling=polling, channel_telegram_enabled=on,
        bot_label="")
    bot.running = True
    return bot


def run_listen(bot):
    """`listen` on a thread, API calls recorded. Any call stops the bot,
    so a mutated guard ends in a recorded call, not in a hang."""
    calls = []

    def api(method, params=None, **kw):
        calls.append(method)
        bot.running = False
        return {"ok": True, "result": []}

    bot.api_call = api
    bot._register_commands_with_telegram = lambda: calls.append(
        "setMyCommands")
    real_sleep = telegram_bot.time.sleep
    import time as _time
    seen = {"n": 0}

    def sleep(_s):
        # The loop that waits for shutdown: let it pass twice, then end.
        seen["n"] += 1
        if seen["n"] >= 2:
            bot.running = False
        real_sleep(0)

    _time.sleep = sleep
    t = threading.Thread(
        target=lambda: bot.listen(checker=None, scheduler=None),
        daemon=True)
    try:
        t.start()
        t.join(10)
    finally:
        _time.sleep = real_sleep
    bot.running = False
    return calls, not t.is_alive()


def main():
    checks = {}

    calls, ended = run_listen(bot_with(on=False))
    checks["switched off: listen ends"] = ended
    checks["…and makes no API call (no command list, no getMe, no poll)"] = (
        calls == [])

    calls, ended = run_listen(bot_with(on=True))
    checks["control: switched on, listen starts with the command list"] = (
        calls[:1] == ["setMyCommands"])

    # ── send_document ───────────────────────────────────────────
    sent = []

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"ok": true}'

    real_urlopen = telegram_bot.urllib.request.urlopen
    telegram_bot.urllib.request.urlopen = (
        lambda req, timeout=None: sent.append(req.full_url) or Resp())
    try:
        got_on = bot_with(on=True).send_document("x.json", b"{}", "cap")
        n_on = len(sent)
        got_off = bot_with(on=False).send_document("x.json", b"{}", "cap")
    finally:
        telegram_bot.urllib.request.urlopen = real_urlopen
    checks["control: switched on, a document is uploaded"] = (
        got_on is True and n_on == 1 and sent[0].endswith("/sendDocument"))
    checks["switched off: send_document returns False"] = got_off is False
    checks["…and nothing reached the network"] = len(sent) == n_on

    failed = [k for k, v in checks.items() if not v]
    for k, v in checks.items():
        print(f"  {'PASS' if v else 'FAIL'} {k}")
    print("FAIL" if failed else "PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
