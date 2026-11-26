#!/usr/bin/env python3
"""Bare `/restart` restarts Docksentry, and stays reachable.

It stopped being reachable in 2.18.0-beta.20. The lifecycle branch
matched `text.startswith("/restart")` — no space — so once bare `/stop`
and `/restart` were routed there to answer with a usage line instead of
silence (2f73b59), it swallowed the bare form as well and the
self-restart branch below it could never run. `/restart` answered
"usage: /restart <name>" and restarted nothing. 2.17.1 is unaffected.

Since D9 nothing is tested in order any more: `_handle_message` looks
the command word up in `_TEXT_ROUTES`, and the restart word's entry says
outright that the exact text `/restart` restarts the bot and everything
else with that word — `/restart web`, `/restart ` with a stray space —
is the lifecycle command. `/restartx` is not a word we have at all.

Asked of the dispatcher's own lookup (scripts/tgroutes.py calls
`telegram_bot._text_route`, the function `_handle_message` calls), not
of a string that happens to be present somewhere.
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
checks["the route table was found, more than 30 words"] = (
    table is not None and len(table) > 30)

_meth = tgroutes.method_for("/restart", table)
checks["bare /restart lands on the self-restart"] = (
    _meth == "_cmd_restart_self")

# The route names a method; the name alone would satisfy a search for
# "restart_self". So the method is read, and the call that does the work
# is what is looked for.
_body = (None if _meth is None else srcslice.method_source(
    TelegramBot, _meth, label=f"telegram_bot.py: {_meth}"))
checks["…which is the one that restarts the bot"] = (
    _body is not None and "self.restart_self(" in _body)

checks["/restart <name> lands on the lifecycle command"] = (
    tgroutes.method_for("/restart web", table) == "_cmd_lifecycle")
checks["…and so does '/restart ' with a stray space: only the exact "
       "word restarts the bot"] = (
    tgroutes.method_for("/restart ", table) == "_cmd_lifecycle")
checks["bare /stop keeps its usage line from the lifecycle command"] = (
    tgroutes.method_for("/stop", table) == "_cmd_lifecycle")
# Not a prefix: `/restartx` is a word we do not have. A lookup that
# could not be asked would also give None, so the table has to be there
# and a word we do have has to be found by the same call.
checks["/restartx is not a restart of anything"] = (
    table is not None and _meth is not None
    and tgroutes.route_for("/restartx", table) is None)

for k, v in checks.items():
    print(("  ✅" if v else "  ❌"), k)
if not all(checks.values()):
    print("FAIL")
    sys.exit(1)
print("PASS")
