#!/usr/bin/env python3
"""Bare `/restart` restarts Docksentry, and stays reachable.

It stopped being reachable in 2.18.0-beta.20. The lifecycle branch
matches `text.startswith("/restart")` — no space — so once bare `/stop`
and `/restart` were routed there to answer with a usage line instead of
silence (2f73b59), it swallowed the bare form as well and the
self-restart branch below it could never run. `/restart` answered
"usage: /restart <name>" and restarted nothing. 2.17.1 is unaffected.

The branch that means "restart the bot" therefore has to be tested for
BEFORE the lifecycle branch, and on an exact match so that `/restart
web` and `/restartx` still go where they always went.

This is checked by asking the dispatcher's own route table: since D7
`_handle_message` walks `_TEXT_ROUTES` in order and the first predicate
that is true answers. The predicates are called against real inputs,
the way the walk calls them (scripts/tgroutes.py), rather than looking
for a string that happens to be present somewhere.
"""
import os
import sys

APP = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, APP)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import srcslice  # noqa: E402
import tgroutes  # noqa: E402
from telegram_bot import TelegramBot  # noqa: E402

checks = {}

table = tgroutes.routes(TelegramBot)
checks["the route table was found, more than 30 routes"] = (
    table is not None and len(table) > 30)
table = table or []


def _route_of(method):
    """Index of the route that names `method`, or None."""
    return next((i for i, r in enumerate(table) if r[1] == method), None)


def _answers(i, text):
    """Whether route `i` alone answers `text`, the same either host count."""
    if i is None:
        return False
    return (tgroutes.matches(table[i], text, False) is True
            and tgroutes.matches(table[i], text, True) is True)


_restart = _route_of("_cmd_restart_self")
checks["the self-restart route matches exactly, not by prefix"] = (
    _answers(_restart, "/restart")
    and not _answers(_restart, "/restart web")
    and not _answers(_restart, "/restartx")
    and not _answers(_restart, "/restart "))

_lifecycle = _route_of("_cmd_lifecycle")
checks["the lifecycle route was found"] = _lifecycle is not None
checks["self-restart is tested BEFORE the lifecycle route"] = (
    _restart is not None and _lifecycle is not None
    and _restart < _lifecycle)

checks["bare /restart lands on the self-restart route"] = (
    _restart is not None and tgroutes.index_for("/restart", table) == _restart)

# The route names a method; the name alone would satisfy a search for
# "restart_self". So the method is read, and the call that does the work
# is what is looked for.
_meth = table[_restart][1] if _restart is not None else None
_body = (None if _meth is None else srcslice.method_source(
    TelegramBot, _meth, label=f"telegram_bot.py: {_meth}"))
checks["…which is the one that restarts the bot"] = (
    _body is not None and "self.restart_self(" in _body)

checks["/restart <name> still lands on the lifecycle route"] = (
    _lifecycle is not None
    and tgroutes.index_for("/restart web", table) == _lifecycle)
checks["/restartx is unchanged — still the lifecycle route"] = (
    _lifecycle is not None
    and tgroutes.index_for("/restartx", table) == _lifecycle)
checks["bare /stop keeps its usage line from the lifecycle route"] = (
    _lifecycle is not None
    and tgroutes.index_for("/stop", table) == _lifecycle)

for k, v in checks.items():
    print(("  ✅" if v else "  ❌"), k)
if not all(checks.values()):
    print("FAIL")
    sys.exit(1)
print("PASS")
