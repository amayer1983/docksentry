#!/usr/bin/env python3
"""Which Telegram route answers a typed text, asked of the route table.

Since the core split (D7) `TelegramBot._handle_message` walks
`_TEXT_ROUTES`, an ordered list of (predicate, method, extra,
falls_through), and the first predicate that is true answers. The
procedures that used to read the elif chain as text ask here instead:
the predicates are called the way the walk calls them, so a check is
about what the dispatcher does with a text, not about a line being
present in the file.

A predicate may read `self._multi()` and nothing else of the bot. It is
called on a stand-in whose `_multi()` answers what the caller asks for;
with `multi=None` both answers are tried, and a text whose route depends
on it gets a FAIL line instead of a guess. A predicate that reads more
of the bot, or raises, is a FAIL line too.

Everything here answers None instead of raising, like srcslice. Not a
`test_*.py` file on purpose, so `verify.py` does not run it as a
procedure of its own.
"""

import srcslice


class _Bot:
    """What a predicate is allowed to see of the bot."""

    def __init__(self, multi):
        self._is_multi = multi

    def _multi(self):
        return self._is_multi


def routes(owner=None):
    """The route table of `owner` (TelegramBot by default), or None with
    a FAIL line when it is not there."""
    if owner is None:
        from telegram_bot import TelegramBot
        owner = TelegramBot
    return srcslice.attr(owner, "_TEXT_ROUTES",
                         label="telegram_bot.py: TelegramBot._TEXT_ROUTES")


def matches(route, text, multi):
    """Whether `route` answers `text` with `_multi()` == multi, or None
    with a FAIL line when its predicate cannot be asked."""
    try:
        return bool(route[0](_Bot(multi), text))
    except Exception as e:                              # noqa: BLE001
        print(f"  FAIL  route {route[1]!r} could not be asked about "
              f"{text!r}: {type(e).__name__}: {e}")
        return None


def winner(text, table, multi):
    """Index of the first route in `table` that answers `text`, or None."""
    if table is None:
        return None
    for i, route in enumerate(table):
        if matches(route, text, multi):
            return i
    return None


def index_for(text, table=None, *, multi=None):
    """Index of the route that answers `text`, or None.

    With `multi=None` both single- and multi-host are asked and must
    agree; when they do not, this is a FAIL line and None."""
    table = routes() if table is None else table
    if multi is not None:
        return winner(text, table, multi)
    one, many = winner(text, table, False), winner(text, table, True)
    if one != many:
        print(f"  FAIL  {text!r} is answered by a different route with "
              f"one host ({_name(table, one)}) than with several "
              f"({_name(table, many)})")
        return None
    return one


def method_for(text, table=None, *, multi=None):
    """Name of the method that answers `text`, or None (see index_for)."""
    table = routes() if table is None else table
    i = index_for(text, table, multi=multi)
    return None if i is None else table[i][1]


def _name(table, i):
    return "nothing" if i is None else table[i][1]
