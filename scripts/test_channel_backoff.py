#!/usr/bin/env python3
""""Not now" is not "no" — the same answer from every channel.

#66 was about SMTP: a relay saying `450 Greylisted — try again later` was
filed as a refusal and the crash alert thrown away while the server was
asking us to come back. Fixing that raised the obvious question about
the other channels, and the answer was measured rather than assumed:

    429 Too Many Requests   → dropped, in all four
    503 Service Unavailable → dropped, in all four

ntfy.sh rate-limits free accounts. A burst of container failures is
exactly when a rate limit is hit and exactly when the message matters,
so the alert most likely to go missing was the one worth having. The
HTTP family was right about refusals — a 401 must not be retried for
fifteen minutes — and wrong about the two statuses whose whole meaning
is "ask again".

One procedure for every channel rather than a copy in each file — and
"every" is what `notifiers.discover()` finds plus Telegram, not a list
typed out here. The typed list had six names on it and the Discord bot
channel was not one of them; measured on 18.11.2026, it dropped every
"not now" status.
The `*_resilience.py` files repeat assertion expressions between
them, and the identical check copied four times is how a rule drifts
in one place and nobody notices. No number here any more: "twenty-five"
could not be reproduced on any reading, and the "24" that replaced it
was wrong too — there are seven such files, not five, and the count
depends on which you take and on whether you read the text or the
tree. What is worth saying is the shape, and the shape is why this
procedure exists. Each channel keeps
its own file for what is genuinely its own; this is the part that has
to be the same everywhere, so it is written once and the table says who
it applies to.

Driven end to end: a real notifier, a real retry queue, an HTTP error
raised where `urlopen` would raise it. What is asserted is whether the
message is waiting afterwards — not which clause was taken.
"""
import ast
import io
import os
import sys
import types
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app",
                                "notifiers"))

import notify_retry  # noqa: E402
from notifiers.base import TEMPORARY_STATUS  # noqa: E402

checks = {}

#: status → is it worth asking again?
#:
#: `500` is on the "no" side on purpose: it is as likely to be a
#: permanent bug on the server as a passing one, and a queue that
#: repeats it every thirty seconds for a quarter of an hour is a loop.
#: If that turns out to be the wrong call it is one line, and this table
#: is where the argument lives.
STATUS = [(408, True), (429, True), (502, True), (503, True), (504, True),
          (400, False), (401, False), (403, False), (404, False),
          (422, False), (500, False)]


def _cfg(**kw):
    base = dict(language="en", bot_label="")
    base.update(kw)
    return types.SimpleNamespace(**base)


def _ntfy():
    from notifiers.ntfy import NtfyNotifier
    return NtfyNotifier(_cfg(
        ntfy_url="https://ntfy.sh", ntfy_topic="docksentry", ntfy_token="",
        ntfy_user="", ntfy_password="", ntfy_priority="default",
        channel_ntfy_enabled=True))


def _gotify():
    from notifiers.gotify import GotifyNotifier
    return GotifyNotifier(_cfg(gotify_url="https://gotify.example",
                               gotify_token="tok",
                               channel_gotify_enabled=True))


def _apprise():
    from notifiers.apprise import AppriseNotifier
    return AppriseNotifier(_cfg(apprise_url="https://apprise.example",
                                apprise_tag="",
                                channel_apprise_enabled=True))


def _matrix():
    from notifiers.matrix import MatrixNotifier
    # `matrix_room`, not `matrix_room_id` — a fixture with the wrong name
    # makes `configured()` False, and then every status looks like "not
    # queued" because nothing was ever sent. That is how this file first
    # reported Matrix as broken when it was not.
    return MatrixNotifier(_cfg(matrix_homeserver="https://matrix.example",
                               matrix_room="!room:example",
                               matrix_token="tok",
                               channel_matrix_enabled=True))


def _discord():
    from notifiers.discord import DiscordNotifier
    return DiscordNotifier(_cfg(discord_webhook="https://discord.example/w",
                                channel_discord_enabled=True))


def _webhook():
    from notifiers.webhook import WebhookNotifier
    return WebhookNotifier(_cfg(webhook_url="https://hook.example",
                                webhook_secret="",
                                channel_webhook_enabled=True))


def _discordbot():
    from notifiers.discordbot import DiscordBotNotifier
    return DiscordBotNotifier(_cfg(discord_bot_token="tok",
                                   discord_bot_channel="123",
                                   channel_discordbot_enabled=True))


def _telegram():
    """A real `TelegramBot`, built without its constructor (which starts
    nothing useful here and needs a token check). The methods are the
    ones under test; only the config is made up — the same build
    `test_telegram_transient.py` uses."""
    import telegram_bot
    b = telegram_bot.TelegramBot.__new__(telegram_bot.TelegramBot)
    b.config = types.SimpleNamespace(
        bot_token="t", chat_id="-1", telegram_topic_id=None, bot_label="",
        channel_telegram_enabled=True)
    b._migrated_chat_id = None
    b._migration_notice_pending = False
    b.t = lambda k, **kw: k
    return b


def _smtp():
    from notifiers.smtp import SmtpNotifier
    return SmtpNotifier(_cfg(smtp_host="mail.example", smtp_port=25,
                             smtp_user="", smtp_password="",
                             smtp_from="ds@example.test",
                             smtp_to="me@example.test", smtp_tls="none",
                             smtp_tls_verify=True,
                             channel_smtp_enabled=True))


#: One builder per channel name. The list of channels is NOT this dict:
#: it is whatever `notifiers.discover()` finds, plus Telegram, which is
#: not a plugin. A channel file dropped into `app/notifiers/` without a
#: row here fails the parity check below by name — it cannot be added
#: unseen. Before this, the list was typed out by hand, and the Discord
#: bot channel was not on it: measured on 18.11.2026, it dropped 408,
#: 429, 502, 503 and 504 while every listed channel held them.
HTTP_DRIVERS = {"ntfy": _ntfy, "gotify": _gotify, "apprise": _apprise,
                "matrix": _matrix, "discord": _discord, "webhook": _webhook,
                "discordbot": _discordbot, "telegram": _telegram}

#: The one channel that does not speak HTTP. Its answers are SMTP reply
#: codes, so it is driven with those (below) instead of the HTTP table;
#: it is named here so that "no HTTP driver" is a decision on record
#: rather than an omission.
SMTP_DRIVERS = {"smtp": _smtp}


class _Recorder:
    """Every sleep anyone asked for, so nothing waits on the clock."""

    def __init__(self):
        self.slept = []

    def __call__(self, s=0, *_a, **_kw):
        self.slept.append(s)


def _queued_after(build, status, headers=None):
    """Send one message into an HTTP `status` through the channel's real
    `send_message`; how many are waiting afterwards, what did it log, and
    what did it sleep?

    `status` "net" is nothing answering at all. Stand-ins are the
    network (`urlopen`), the clock (`time.sleep`, and the `sleep`
    `DiscordREST` is built with — its default is bound when the module
    loads, so patching `time.sleep` does not reach it) and the queue's
    clock. The classification is never stood in for.
    """
    import contextlib
    import time as _time

    import discord_rest
    q = notify_retry.RetryQueue(clock=lambda: 0.0, wall=lambda: 0.0)
    real_queue, notify_retry.queue = notify_retry.queue, q
    real_open = urllib.request.urlopen
    rec = _Recorder()

    def _raise(*_a, **_kw):
        if status == "net":
            raise urllib.error.URLError("connection refused")
        raise urllib.error.HTTPError("https://example/x", status, "nope",
                                     dict(headers or {}), io.BytesIO(b"{}"))

    real_rest = discord_rest.DiscordREST

    class _Clocked(real_rest):
        def __init__(self, token, **kw):
            kw["sleep"] = rec
            super().__init__(token, **kw)

    urllib.request.urlopen = _raise
    real_sleep, _time.sleep = _time.sleep, rec
    discord_rest.DiscordREST = _Clocked
    log = io.StringIO()
    try:
        with contextlib.redirect_stdout(log):
            build().send_message("three containers failed to update")
        return q.pending(), log.getvalue(), rec.slept
    finally:
        urllib.request.urlopen = real_open
        _time.sleep = real_sleep
        discord_rest.DiscordREST = real_rest
        notify_retry.queue = real_queue


# ── parity: every channel there is, not the ones somebody listed ─────
import notifiers                                              # noqa: E402

_discovered = {c.name: c for c in notifiers.discover()}
import telegram_bot as _tgmod                                 # noqa: E402
_discovered["telegram"] = _tgmod.TelegramBot

_no_driver = sorted(n for n in _discovered
                    if n not in HTTP_DRIVERS and n not in SMTP_DRIVERS)
checks["every discovered channel, and Telegram, is driven here"] = (
    not _no_driver)
if _no_driver:
    print(f"      → no driver for: {_no_driver} — add one to HTTP_DRIVERS "
          f"(or SMTP_DRIVERS) in this file")
# A builder that hands back some other class would make the row a
# formality. `type(...) is`, not `isinstance`: the bot channel IS a
# subclass of the webhook channel, and building the webhook for it
# would pass an isinstance check while testing the wrong pipe.
_wrong = sorted(n for n, b in {**HTTP_DRIVERS, **SMTP_DRIVERS}.items()
                if n in _discovered and type(b()) is not _discovered[n])
checks["…each by its own class, not a stand-in"] = not _wrong
if _wrong:
    print(f"      → builder returns another class for: {_wrong}")
# And configured, or every status reads as "dropped" because nothing
# was sent — how Matrix once looked broken here when it was not.
_unconf = sorted(n for n, b in {**HTTP_DRIVERS, **SMTP_DRIVERS}.items()
                 if n != "telegram" and not b().configured())
checks["…and each builder is a configured channel"] = not _unconf
if _unconf:
    print(f"      → not configured: {_unconf}")

_expected_held = sorted(TEMPORARY_STATUS)
for name in sorted(_discovered):
    build = HTTP_DRIVERS.get(name)
    if build is None:
        continue
    held, dropped = [], []
    for status, retryable in STATUS:
        waiting = _queued_after(build, status)[0] > 0
        (held if waiting else dropped).append(status)
        if waiting != retryable:
            print(f"      → {name}: HTTP {status} "
                  f"{'was held' if waiting else 'was dropped'}, "
                  f"expected the opposite")
    checks[f"{name}: a 'not now' answer is held for another go"] = (
        held == [s for s, r in STATUS if r])
    # The other half, and it is the one that stops this being satisfied
    # by a channel that queues everything: a refusal must NOT come back
    # every thirty seconds for a quarter of an hour.
    checks[f"{name}: …and a refusal is not asked again"] = (
        dropped == [s for s, r in STATUS if not r])
    # Exactly the shared table — not a superset that also happens to
    # cover this file's sample of refusals.
    checks[f"{name}: …it holds exactly TEMPORARY_STATUS"] = (
        sorted(held) == _expected_held)
    # The case every channel had before #66: nothing answers.
    checks[f"{name}: …and a dead network is held too"] = (
        _queued_after(build, "net")[0] == 1)

# ── SMTP: the same split, in its own language ───────────────────────
# Not HTTP, so not the table above. A reply code decides: 4xx is "come
# back later" (greylisting, #66), 5xx is "no". Driven through the real
# `send_message` with only the relay stood in for.
import smtplib                                                # noqa: E402

SMTP_STATUS = [(421, True), (450, True), (451, True), (452, True),
               (550, False), (553, False), (554, False)]


def _smtp_queued_after(build, code):
    import contextlib

    class _Relay:
        def __init__(self, *_a, **_kw):
            if code == "net":
                raise ConnectionRefusedError(111, "connection refused")

        def send_message(self, *_a, **_kw):
            raise smtplib.SMTPSenderRefused(code, b"x", "ds@example.test")

        def quit(self):
            pass

    q = notify_retry.RetryQueue(clock=lambda: 0.0, wall=lambda: 0.0)
    real_queue, notify_retry.queue = notify_retry.queue, q
    real_smtp, smtplib.SMTP = smtplib.SMTP, _Relay
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            build().send_message("three containers failed to update")
        return q.pending()
    finally:
        smtplib.SMTP = real_smtp
        notify_retry.queue = real_queue


for name, build in SMTP_DRIVERS.items():
    _held = [c for c, _r in SMTP_STATUS if _smtp_queued_after(build, c) > 0]
    checks[f"{name}: a 4xx reply is held, a 5xx is not"] = (
        _held == [c for c, r in SMTP_STATUS if r])
    if _held != [c for c, r in SMTP_STATUS if r]:
        print(f"      → {name}: held {_held}")
    checks[f"{name}: …and a dead network is held too"] = (
        _smtp_queued_after(build, "net") == 1)

# ── the Discord bot channel and a 429 that names its wait ────────────
# Same shape as the webhook path: a short `Retry-After` is waited out in
# place (so it is tried again, and nothing waits on the queue for it),
# one longer than the budget is not slept on and goes to the queue.
# `DiscordREST` does the waiting; this checks that what reaches the
# channel afterwards is held rather than dropped.
_n, _log, _slept = _queued_after(_discordbot, 429, {"Retry-After": "2"})
checks["discordbot: a short Retry-After is waited out in place"] = (
    2.0 in _slept)
checks["discordbot: …and a 429 that outlasts the attempts is held"] = _n == 1
_n, _log, _slept = _queued_after(_discordbot, 429, {"Retry-After": "3600"})
checks["discordbot: an hour-long Retry-After is not slept through"] = (
    not any(s >= 3600 for s in _slept))
checks["discordbot: …and the alert is held instead"] = _n == 1
# The counter-direction through the same pipe: a 403 (missing channel
# permission) is a no, and says so without the holding line.
_n, _log, _slept = _queued_after(_discordbot, 403)
checks["discordbot: a 403 is not held and does not claim to be"] = (
    _n == 0 and "holding" not in _log)

# ── Apprise: a temporary answer does not send anyone to the config ───
# 408 and 429 are 4xx, and the hint for 4xx was "check APPRISE_URL and
# APPRISE_URLS" — measured printed for both, for an answer that means
# "later".
for _code in TEMPORARY_STATUS:
    _n, _log, _s = _queued_after(_apprise, _code)
    checks[f"apprise: HTTP {_code} does not point at the settings"] = (
        "check APPRISE_URL" not in _log and _n == 1)
for _code in (400, 401, 404):
    _n, _log, _s = _queued_after(_apprise, _code)
    checks[f"apprise: …while HTTP {_code} still does"] = (
        "check APPRISE_URL and APPRISE_URLS" in _log and _n == 0)

# The table itself has to match what the shared helper believes, or two
# ideas of "temporary" drift apart in two files.
checks["the table and TEMPORARY_STATUS agree"] = (
    sorted(s for s, r in STATUS if r) == sorted(TEMPORARY_STATUS))

# …and a held message really is the message, not an empty placeholder.
q = notify_retry.RetryQueue(clock=lambda: 0.0, wall=lambda: 0.0)
_real = notify_retry.queue
notify_retry.queue = q
_open = urllib.request.urlopen
urllib.request.urlopen = lambda *_a, **_kw: (_ for _ in ()).throw(
    urllib.error.HTTPError("https://x", 429, "slow down", {}, io.BytesIO(b"{}")))
try:
    _ntfy().send_message("three containers failed to update")
    checks["the held message is the alert, not an empty entry"] = (
        q.pending() == 1
        and "three containers failed" in q._items[0]["text"])
finally:
    urllib.request.urlopen = _open
    notify_retry.queue = _real

# ── a `Retry-After` the server names is honoured, within reason ──────
# Waiting out a two-second limit in place is right: a trip through the
# queue would cost the message thirty seconds for nothing. Sleeping as
# long as the server asks is not — `Retry-After: 3600` is a legal
# answer, and a notifier that obeys it has stopped being a notifier for
# an hour, on the thread that also runs the monitor ticks.
#
# This path is shared by Discord webhooks and the generic webhook. Not
# four: ntfy, Gotify, Apprise and Matrix each have their own
# `_post_text` and honour no `Retry-After` at all, which the first
# version of this comment got wrong — it claimed four and nothing here
# says anything about those four.
import time as _time                                          # noqa: E402

import retry_after as _ra                                     # noqa: E402
from notifiers import base as _base                           # noqa: E402


def _slept_for(retry_after):
    """How long the shared path sleeps when the server says to wait.

    `_base.time` *is* the `time` module, so patching both names put the
    recorder back in place in the `finally` and left `time.sleep`
    monkey-patched for the rest of the process. One name, restored.
    """
    slept = []
    attempts = []
    real_sleep = _time.sleep
    _time.sleep = lambda s: slept.append(s)
    real_open = urllib.request.urlopen

    def _limited(*_a, **_kw):
        attempts.append(1)
        raise urllib.error.HTTPError(
            "https://example/x", 429, "slow down",
            {"Retry-After": str(retry_after)}, io.BytesIO(b"{}"))

    urllib.request.urlopen = _limited
    try:
        _base.post_json_with_retry("https://example/x", {"a": 1}, {},
                                   "test", on_network_failure=lambda: None)
    finally:
        urllib.request.urlopen = real_open
        _time.sleep = real_sleep
    return slept, len(attempts)


_short, _tries = _slept_for(2)
checks["a short rate limit is waited out in place"] = 2 in _short
checks["…and the request is tried again after it"] = _tries > 1

_long, _tries = _slept_for(3600)
checks["an hour-long one is not slept through"] = not any(
    s >= 3600 for s in _long)
checks["…it goes to the queue instead"] = _tries == 1

# The cap is for the whole send, not for each attempt. Two answers of
# `Retry-After: 60` used to mean `slept=[60.0, 60.0]` — two minutes on
# the scheduler's thread, where the commit that added the cap had
# claimed "a rate limit that cannot put the scheduler to sleep".
_at_cap, _tries = _slept_for(_ra.MAX_TOTAL_WAIT)
checks["the whole send waits at most the budget, not that per attempt"] = (
    sum(_at_cap) <= _ra.MAX_TOTAL_WAIT)
checks["…and the budget is spent, so the rest goes to the queue"] = (
    len(_at_cap) == 1)

# A server may answer anything at all, including something hostile.
# `float("-1") <= 60` is true and `time.sleep(-1)` raises — measured
# propagating out of `post_json_with_retry`, past a channel's promise
# never to raise into the facade, and the alert was lost *without*
# reaching the queue because `on_network_failure` was never called.
_held = []
for _hostile in ("-1", "-3600", "nan", "inf", "tomorrow", ""):
    _s, _t = _slept_for(_hostile)
    _held.append((_hostile, _s, _t))
checks["a hostile Retry-After is not slept on"] = all(
    s == [] for _v, s, _t in _held)
checks["…and does not raise out of the notifier"] = all(
    t == 1 for _v, _s, t in _held)
for _v, _s, _t in _held:
    if _s or _t != 1:
        print(f"      → Retry-After {_v!r}: slept={_s}, attempts={_t}")

# …and the one message still ends up held, which is the whole point of
# refusing to sleep: the slow path is the correct one.
_q = notify_retry.RetryQueue(clock=lambda: 0.0, wall=lambda: 0.0)
_real_q, notify_retry.queue = notify_retry.queue, _q
_open2 = urllib.request.urlopen
urllib.request.urlopen = lambda *_a, **_kw: (_ for _ in ()).throw(
    urllib.error.HTTPError("https://x", 429, "slow down",
                           {"Retry-After": "-1"}, io.BytesIO(b"{}")))
try:
    _ntfy().send_message("three containers failed to update")
    checks["…the alert is held rather than lost"] = _q.pending() == 1
finally:
    urllib.request.urlopen = _open2
    notify_retry.queue = _real_q

# The three call sites take one number from one place, rather than
# three literals that happen to agree. Value equality was the first
# check here and it held nothing — an audit put the two `60.0`
# literals back, one at a time, and it stayed green, which is exactly
# the state the comment above says was fixed. Read as a tree: each
# module's name has to be *assigned from* `retry_after`.
import ast as _ast                                             # noqa: E402
import os as _os                                               # noqa: E402

from discord_rest import MAX_RETRY_AFTER as _dc_cap            # noqa: E402
from telegram_bot import TelegramBot as _TB                    # noqa: E402

checks["all three in-line waits agree on the number"] = (
    _dc_cap == _ra.MAX_TOTAL_WAIT
    and _TB.MAX_RETRY_AFTER == _ra.MAX_TOTAL_WAIT)

_APP = _os.path.join(_os.path.dirname(__file__), "..", "app")
_borrowed = {}
for _file in ("discord_rest.py", "telegram_bot.py"):
    _tree = _ast.parse(open(_os.path.join(_APP, _file),
                            encoding="utf-8").read())
    _borrowed[_file] = any(
        isinstance(n, ast.Assign)
        and any(getattr(t, "id", getattr(t, "attr", "")) == "MAX_RETRY_AFTER"
                for t in n.targets)
        and any(isinstance(sub, ast.Attribute)
                and getattr(sub.value, "id", "") in ("_ra", "retry_after")
                for sub in ast.walk(n.value))
        for n in _ast.walk(_tree))
checks["…because they take it from one place, not three literals"] = all(
    _borrowed.values())
if not all(_borrowed.values()):
    print(f"      → own literal in: "
          f"{[f for f, ok in _borrowed.items() if not ok]}")

# ── a long startup notice reaches Discord whole (pre-tag audit P18) ──
# One line per kept note: two hosts down with five notes each come to
# about 2400 characters. The webhook posted it whole and Discord refused
# it (over 2000), the bot channel cut it at 1900 without a word, while
# Telegram split it.
import notifiers.discord as _nd  # noqa: E402
import discord_rest as _dr  # noqa: E402

_LONG = "\n".join(f"⚠️ An update to `web{i}` @nas{i % 2} was cut off when "
                  f"its host stopped answering, and the container is "
                  f"stopped. It was not started again — it needs a hand. "
                  f"(note {i})" for i in range(14))
_hook_posts, _bot_posts = [], []
_real_pj, _real_rest = _nd.post_json_with_retry, _dr.DiscordREST


class _Rest:
    def __init__(self, token):
        pass

    def create_message(self, channel, content, embeds=None):
        _bot_posts.append(content)


_nd.post_json_with_retry = lambda url, payload, *a, **k: _hook_posts.append(
    payload.get("content"))
_dr.DiscordREST = _Rest
try:
    _discord().send_message(_LONG)
    _discordbot().send_message(_LONG)
    _n_hook, _n_bot = len(_hook_posts), len(_bot_posts)
    _discord().send_message("short")
    _discordbot().send_message("short")
    _discordbot().post({"content": "z" * 2500})
finally:
    _nd.post_json_with_retry, _dr.DiscordREST = _real_pj, _real_rest
checks["F9 P18: a startup notice over 2000 characters reaches the Discord "
       "webhook in pieces Discord takes, nothing lost"] = (
    len(_LONG) > 2000 and _n_hook >= 2
    and all(len(p) <= 1900 for p in _hook_posts[:_n_hook])
    and "\n".join(_hook_posts[:_n_hook]) == _LONG)
checks["…and the bot channel the same, not cut at 1900"] = (
    _n_bot >= 2 and all(len(p) <= 1900 for p in _bot_posts[:_n_bot])
    and "\n".join(_bot_posts[:_n_bot]) == _LONG)
checks["F9 P18, other way: a short one is one post, as it was"] = (
    _hook_posts[_n_hook:] == ["short"] and _bot_posts[_n_bot:_n_bot + 1]
    == ["short"])
# F12: never an empty piece. A line of exactly the limit followed by an
# empty one left an empty last piece, posted as an empty message, which
# Discord refuses (delta audit of 3.0).
_hook_posts2 = []
_nd.post_json_with_retry = lambda url, payload, *a, **k: _hook_posts2.append(
    payload.get("content"))
try:
    _discord().send_message("y" * _nd.CONTENT_MAX + "\n")
    _discord().send_message("y" * _nd.CONTENT_MAX + "\n\n\nz")
finally:
    _nd.post_json_with_retry = _real_pj
checks["F12: a line of exactly the limit and an empty one after it — no "
       "empty post, nothing lost"] = (
    bool(_hook_posts2) and all((p or "").strip() for p in _hook_posts2)
    and _hook_posts2[0] == "y" * _nd.CONTENT_MAX
    and _hook_posts2[-1].strip() == "z")
# F12: a piece that does not arrive stops the rest; the retry queue sends
# the whole text again (`_post_text`'s promise).
_tries = []


def _down(url, payload, *a, on_network_failure=None, **k):
    _tries.append(payload.get("content"))
    if on_network_failure:
        on_network_failure()


_nd.post_json_with_retry = _down
try:
    _arrived = _discord()._post_text(_LONG)
finally:
    _nd.post_json_with_retry = _real_pj
checks["F12: a piece of a long notice that does not arrive stops the rest, "
       "and says it did not arrive"] = (
    len(_tries) == 1 and _arrived is False)
checks["…and a single payload over the limit is cut with a mark in the "
       "bot channel, not in silence"] = (
    len(_bot_posts) == _n_bot + 2 and len(_bot_posts[-1]) <= 1900
    and _bot_posts[-1].endswith("…"))

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
