#!/usr/bin/env python3
"""Which Telegram route answers a typed text, asked of the dispatcher.

Since D9 `TelegramBot._handle_message` looks the command word up in
`_TEXT_ROUTES`, a dict from word to entry, through
`telegram_bot._text_route` — the one function that decides which method
answers a text. The procedures that used to read the elif chain as text
ask that same function here, so a check is about what the dispatcher
does with a text, not about a line being present in the file.

Before D9 the table was an ordered list of predicates (D7) and this
module called them on a stand-in; the lookup reads nothing of the bot
any more, so there is nothing to stand in for.

Everything here answers None instead of raising, like srcslice: a
missing table or lookup, or one that raises, is a FAIL line. Not a
`test_*.py` file on purpose, so `verify.py` does not run it as a
procedure of its own.
"""

import srcslice


def routes(owner=None):
    """The route table of `owner` (TelegramBot by default), or None with
    a FAIL line when it is not there or is not a word → entry dict."""
    if owner is None:
        from telegram_bot import TelegramBot
        owner = TelegramBot
    table = srcslice.attr(owner, "_TEXT_ROUTES",
                          label="telegram_bot.py: TelegramBot._TEXT_ROUTES")
    if table is not None and not isinstance(table, dict):
        print(f"  FAIL  telegram_bot.py: TelegramBot._TEXT_ROUTES is a "
              f"{type(table).__name__}, not a word → entry dict")
        return None
    return table


def route_for(text, table=None):
    """The route `(method, extra, falls_through)` that answers `text`,
    as `_handle_message` picks it, or None — for a text that is not a
    command of ours, and with a FAIL line when the lookup cannot be
    asked."""
    table = routes() if table is None else table
    if table is None:
        return None
    import telegram_bot
    lookup = getattr(telegram_bot, "_text_route", None)
    if lookup is None:
        print("  FAIL  telegram_bot.py: _text_route not found")
        return None
    try:
        return lookup(table, text)[1]
    except Exception as e:                              # noqa: BLE001
        print(f"  FAIL  the route of {text!r} could not be looked up: "
              f"{type(e).__name__}: {e}")
        return None


def method_for(text, table=None):
    """Name of the method that answers `text`, or None (see route_for)."""
    route = route_for(text, table)
    return None if route is None else route[0]
