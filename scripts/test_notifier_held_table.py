#!/usr/bin/env python3
"""Nine channels by four messages: what is held when the network is down.

`docs/notifications.md` says which message is held on which channel, as
a table. This procedure drives every cell of that table and then reads
the table in the docs against what it measured, so "all channels" is
counted here and not estimated there.

The four messages: a plain alert, "updates available", the result of an
update, the weekly report. The nine channels: Telegram, the Discord
webhook, the Discord bot channel, the generic webhook, e-mail, ntfy,
Gotify, Apprise and Matrix.

Until 3.0.0-beta.4 the five channels at the end of that list posted
"updates available" and the result without a word to the retry queue:
the network down at that moment meant the message was gone, while a
crash alert on the same channel was held and sent again.

Each cell goes through the channel's real send method, its real
transport code and the real queue. Stood in: the network (`urlopen`,
`smtplib.SMTP`, Telegram's `api_call`), the sleeps, and the queue's
clock, which is handed in.

A cell reads "held" when all three hold:
  * network down at the send: nothing arrives, one entry waits;
  * network back at the flush three minutes on: it arrives once, with
    its own words and with the delay line, and a second flush sends
    nothing;
  * network up at the send: it arrives once, nothing waits, and it does
    not say it is late.
"""

import contextlib
import io
import json
import os
import re
import shutil
import smtplib
import sys
import tempfile
import time
import types
import urllib.error
import urllib.request

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

import notify_retry  # noqa: E402
import discord_rest  # noqa: E402
import test_telegram_dispatch_matrix as m  # noqa: E402

checks = {}

DELAY = (r"⏳ Delayed 3m — could not be delivered when this fired\. "
         r"It happened at \d\d:\d\d:\d\d\.")


# ── the network ───────────────────────────────────────────────────────
class _Wire:
    """What the network does, and everything that got an answer.

    `mode` is "up", "down" (nothing answers), "refused" (an answer that
    says no: HTTP 400, SMTP 550, Telegram `ok: false`), "later" (HTTP
    503, SMTP 450) or "took" (it arrives and the line dies before the
    answer)."""

    def __init__(self):
        self.mode = "up"
        self.landed = []          # flat text of what arrived
        self.urls = []            # where each of those went
        self.refuse_next = 0      # this many requests get a 400 first
        self.script = []          # modes for the first requests, in order

    # HTTP: every channel but e-mail and Telegram ends here.
    def urlopen(self, req, timeout=None):
        step = self.script.pop(0) if self.script else self.mode
        if step == "refused" and step != self.mode:
            raise urllib.error.HTTPError(req.full_url, 400, "no", {},
                                         io.BytesIO(b"{}"))
        if self.mode == "down":
            raise urllib.error.URLError("network is unreachable")
        if self.refuse_next and self.mode == "up":
            self.refuse_next -= 1
            raise urllib.error.HTTPError(req.full_url, 400, "no", {},
                                         io.BytesIO(b"{}"))
        if self.mode in ("refused", "later"):
            raise urllib.error.HTTPError(
                req.full_url, 400 if self.mode == "refused" else 503,
                "no", {}, io.BytesIO(b"{}"))
        raw = (req.data or b"").decode("utf-8")
        try:
            body = json.dumps(json.loads(raw), ensure_ascii=False,
                              sort_keys=True)
        except ValueError:
            body = raw
        head = json.dumps(sorted(req.header_items()), ensure_ascii=False)
        self.landed.append(head + "\n" + body)
        self.urls.append(req.full_url)
        if self.mode == "took":
            raise urllib.error.URLError("timed out")
        return _Answer()

    # Telegram.
    def api_call(self, method, data=None, *a, **k):
        if method != "sendMessage":
            return {"ok": True, "result": {}}
        if self.mode == "down":
            return None
        if self.mode == "refused":
            return {"ok": False, "description": "Bad Request: no"}
        self.landed.append(json.dumps(dict(data), ensure_ascii=False,
                                      sort_keys=True))
        return {"ok": True, "result": {"message_id": 7}}


class _Answer:
    status = 200

    def read(self):
        return b"{}"

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _smtp_class(wire):
    """A `smtplib.SMTP` stand-in on `wire`. It keeps the real order of
    a delivery, because the code under test watches one point of it:
    `send_message` leads to `data()`, which waits for the `354` through
    `getreply` and only then hands the body over."""

    class _Transport:
        def __init__(self, *a, **kw):
            if wire.mode == "down":
                raise smtplib.SMTPServerDisconnected("network down")

        def starttls(self, context=None):
            pass

        def login(self, u, p):
            pass

        def getreply(self):
            return (354, b"go ahead")

        def data(self, arg):
            code, _msg = self.getreply()
            if code != 354:
                raise smtplib.SMTPDataError(code, _msg)
            wire.landed.append(arg)
            wire.urls.append("smtp")
            if wire.mode == "took":
                raise smtplib.SMTPServerDisconnected("died mid-body")
            return (250, b"ok")

        def send_message(self, msg, to_addrs=None):
            if wire.mode == "later":
                raise smtplib.SMTPSenderRefused(
                    450, b"4.2.0 Greylisted", "ds@example.test")
            if wire.mode == "refused":
                raise smtplib.SMTPRecipientsRefused(
                    {"ops@example.test": (550, b"5.1.1 No such user")})
            # As the mail client shows it: the header and the body
            # decoded, not the transfer encoding.
            import email
            import email.policy
            parsed = email.message_from_string(
                msg.as_string(), policy=email.policy.default)
            return self.data(f"Subject: {parsed['Subject']}\n"
                             f"Message-ID: {parsed['Message-ID']}\n\n"
                             f"{parsed.get_content()}")

        def quit(self):
            pass

    return _Transport


# ── the nine channels ─────────────────────────────────────────────────
def _cfg(**kw):
    base = dict(bot_label="", language="en", quiet_hours_start="",
                quiet_hours_end="", maintenance_mode=False)
    base.update(kw)
    return types.SimpleNamespace(**base)


def _plugins():
    from notifiers.apprise import AppriseNotifier
    from notifiers.discord import DiscordNotifier
    from notifiers.discordbot import DiscordBotNotifier
    from notifiers.gotify import GotifyNotifier
    from notifiers.matrix import MatrixNotifier
    from notifiers.ntfy import NtfyNotifier
    from notifiers.smtp import SmtpNotifier
    from notifiers.webhook import WebhookNotifier
    return {
        "Discord webhook": lambda: DiscordNotifier(_cfg(
            discord_webhook="https://discord.example/w")),
        "Discord bot": lambda: DiscordBotNotifier(_cfg(
            discord_bot_token="tok", discord_bot_channel="123")),
        "Generic webhook": lambda: WebhookNotifier(_cfg(
            webhook_url="https://hook.example/in")),
        "E-mail": lambda: SmtpNotifier(_cfg(
            smtp_host="h", smtp_port=25, smtp_user="", smtp_password="",
            smtp_from="Docksentry <ds@example.test>",
            smtp_to="ops@example.test", smtp_tls="none",
            smtp_tls_verify=True)),
        "ntfy": lambda: NtfyNotifier(_cfg(
            ntfy_url="https://ntfy.example/alerts", ntfy_server="",
            ntfy_topic="", ntfy_token="", ntfy_user="",
            ntfy_password="")),
        "Gotify": lambda: GotifyNotifier(_cfg(
            gotify_url="https://gotify.example", gotify_token="app")),
        "Apprise": lambda: AppriseNotifier(_cfg(
            apprise_url="https://apprise.example/notify/ds",
            apprise_urls="", apprise_tag="")),
        "Matrix": lambda: MatrixNotifier(_cfg(
            matrix_homeserver="https://matrix.example",
            matrix_token="tok", matrix_room="!room:matrix.example")),
    }


def _update():
    return {"name": "plex0", "image": "linuxserver/plex0:latest",
            "size": "1 GB", "created": "today"}


#: message -> (how a plugin channel sends it, a word only it carries)
PLUGIN_SENDS = {
    "Alert": (lambda ch: ch.send_message("jellyfin crashed"), "jellyfin"),
    "Updates available": (
        lambda ch: ch.send_updates_available([_update()]), "plex0"),
    "Update result": (
        lambda ch: ch.send_update_result(
            "sonarr", "linuxserver/sonarr:latest", False, "pull failed"),
        "sonarr"),
    "Weekly report": (
        lambda ch: ch.send_weekly_report(
            {"successes": 3, "failures": 1}, "weekly words",
            {"title": "Seven days of updates",
             "description": "weekly words"}),
        "weekly words"),
}


def _telegram_result(bot):
    # Telegram gets no card per container: a batch closes with one
    # message, and this is the sender the batch is given for it.
    import telegram_bot
    telegram_bot.batch_status(bot).say("sonarr: update failed")


#: The same four as Telegram gets them. An alert comes through the
#: seam's `announce`, unattended; the weekly report with the call
#: `weekly_report.maybe_send_weekly_report` makes.
TELEGRAM_SENDS = {
    "Alert": (lambda bot: __import__("broadcast").Broadcast(
        telegram=bot).announce("jellyfin crashed"), "jellyfin"),
    "Updates available": (
        lambda bot: bot.notify_updates(
            [dict(_update(), host="local")]), "plex0"),
    "Update result": (_telegram_result, "sonarr"),
    "Weekly report": (
        lambda bot: bot.send_message("weekly words", auto=False),
        "weekly words"),
}

MESSAGES = list(PLUGIN_SENDS)


def _telegram():
    bot = m.build("multi")[0]
    del bot.send_message          # the fixture's recorder; the real one
    return bot


def _channels():
    out = {"Telegram": (_telegram, TELEGRAM_SENDS)}
    for name, build in _plugins().items():
        out[name] = (build, PLUGIN_SENDS)
    return out


def run(build, send, at_send="down", then="up", flush_at=180.0,
        switch_off=False, flushes=2, refuse_first=0, script=()):
    """One message into a network that is `at_send`, then `flushes`
    flushes with the network `then`, the first at `flush_at` seconds.

    Returns how many waited after the send, what arrived at the send,
    what each flush delivered, how many wait at the end, the log, and
    the wire."""
    now = {"t": 0.0}
    q = notify_retry.RetryQueue(clock=lambda: now["t"], wall=lambda: 0.0)
    real_queue, notify_retry.queue = notify_retry.queue, q
    real_open = urllib.request.urlopen
    real_sleep = time.sleep
    real_rest = discord_rest.DiscordREST
    real_smtp = smtplib.SMTP

    class _NoWait(real_rest):
        def __init__(self, token, **kw):
            kw["sleep"] = lambda *_a, **_k: None
            super().__init__(token, **kw)

    wire = _Wire()
    wire.mode = at_send
    wire.script = list(script)
    urllib.request.urlopen = wire.urlopen
    smtplib.SMTP = _smtp_class(wire)
    time.sleep = lambda *_a, **_k: None
    discord_rest.DiscordREST = _NoWait
    log = io.StringIO()
    try:
        with contextlib.redirect_stdout(log):
            ch = build()
            if hasattr(ch, "api_call"):
                ch.api_call = wire.api_call
            send(ch)
            waiting = q.pending()
            at_first = list(wire.landed)
            wire.mode = then
            wire.refuse_next = refuse_first
            if switch_off:
                setattr(ch.config, f"channel_{ch.name}_enabled", False)
            per_flush = []
            for i in range(flushes):
                now["t"] = flush_at + 30.0 * i
                seen = len(wire.landed)
                q.flush()
                per_flush.append(wire.landed[seen:])
            left = q.pending()
        return waiting, at_first, per_flush, left, log.getvalue(), wire
    finally:
        urllib.request.urlopen = real_open
        smtplib.SMTP = real_smtp
        time.sleep = real_sleep
        discord_rest.DiscordREST = real_rest
        notify_retry.queue = real_queue


def _refused_at_the_resend():
    """Every channel, every message: the network is down at the send and
    the service says no at the flush. Nothing arrived, so nothing may
    say it did, and it is not tried again. A no at the send itself is
    not held at all."""
    for cname, (build, sends) in _channels().items():
        for mname in MESSAGES:
            send, _word = sends[mname]
            tag = f"{cname}, {mname.lower()}"
            waiting, _a, flushed, left, log, _w = run(build, send,
                                                      then="refused")
            checks[f"{tag}: refused at the resend -> given up, not logged "
                   f"as delivered"] = (
                waiting == 1 and flushed == [[], []] and left == 0
                and "delivered a held" not in log
                and "another attempt would not help" in log)
            waiting, at_first, flushed, left, _log, _w = run(
                build, send, at_send="refused")
            checks[f"{tag}: refused at the send -> nothing waits"] = (
                waiting == 0 and at_first == [] and flushed == [[], []])


def _one_part_refused():
    """Discord sends a long list in two messages, and a long text in
    pieces. A held one whose first part is refused at the resend still
    sends the rest, and does not count as delivered."""
    many = [dict(_update(), name=f"plex{i}") for i in range(30)]
    sends = {
        "a list in two parts": lambda ch: ch.send_updates_available(many),
        "a text in pieces": lambda ch: ch.send_message("x" * 3000),
    }
    for cname in ("Discord webhook", "Discord bot"):
        for what, send in sends.items():
            waiting, _a, flushed, left, log, _w = run(
                _plugins()[cname], send, refuse_first=1)
            checks[f"{cname}, {what}: the first refused at the resend -> "
                   f"the other arrives, and it is not logged as "
                   f"delivered"] = (
                waiting == 1 and len(flushed[0]) >= 1 and flushed[1] == []
                and left == 0 and "delivered a held" not in log
                and "another attempt would not help" in log)
    # The other direction: the first try itself was answered "no" for
    # one part and got no answer for the next. Only that next one is
    # held, and it arrives.
    waiting, _a, flushed, left, log, _w = run(
        _plugins()["Discord webhook"], sends["a list in two parts"],
        script=("refused",))
    checks["Discord webhook: the first part refused at the send, the second "
           "held -> it arrives and is logged as delivered, not given up"] = (
        waiting == 1 and len(flushed[0]) == 1 and flushed[1] == []
        and left == 0 and "delivered a held" in log
        and "another attempt would not help" not in log)


def measure():
    """The table: {channel: {message: "held" or "lost"}}, and the
    checks behind every cell."""
    table = {}
    for cname, (build, sends) in _channels().items():
        table[cname] = {}
        for mname in MESSAGES:
            send, word = sends[mname]
            tag = f"{cname}, {mname.lower()}"

            waiting, at_first, flushed, left, log, _w = run(build, send)
            down = waiting == 1 and at_first == []
            late = (len(flushed[0]) == 1 and word in flushed[0][0]
                    and bool(re.search(DELAY, flushed[0][0]))
                    and flushed[1] == [] and left == 0)
            waiting, at_first, flushed, left, log, _w = run(
                build, send, at_send="up")
            fresh = (waiting == 0 and len(at_first) == 1
                     and word in at_first[0]
                     and "Delayed" not in at_first[0]
                     and flushed == [[], []])
            checks[f"{tag}: network down at the send -> nothing arrives, "
                   f"it waits"] = down
            checks[f"{tag}: …back at the flush -> it arrives once, and "
                   f"says it is late"] = late
            checks[f"{tag}: network up -> once, nothing waits, no delay "
                   f"line"] = fresh
            table[cname][mname] = ("held" if down and late and fresh
                                   else "lost")
    return table


def _the_five(table):
    """What is new for e-mail, ntfy, Gotify, Apprise and Matrix: the
    counter-directions of the two messages they did not hold, and what
    a late one looks like."""
    plugins = _plugins()
    for cname in ("E-mail", "ntfy", "Gotify", "Apprise", "Matrix"):
        build = plugins[cname]
        for mname in ("Updates available", "Update result"):
            send, word = PLUGIN_SENDS[mname]
            tag = f"{cname}, {mname.lower()}"

            waiting, at_first, flushed, left, log, _w = run(
                build, send, switch_off=True)
            checks[f"{tag}: channel switched off before the flush -> not "
                   f"sent"] = (
                waiting == 1 and flushed == [[], []] and left == 0
                and "switched off while it waited" in log)

            waiting, at_first, flushed, left, log, _w = run(
                build, send, at_send="refused")
            checks[f"{tag}: a refusal is not held"] = (
                waiting == 0 and at_first == [] and flushed == [[], []])

            waiting, at_first, flushed, left, log, _w = run(
                build, send, at_send="later")
            checks[f"{tag}: a 'later' from the server is held like a "
                   f"dead network"] = (
                waiting == 1 and len(flushed[0]) == 1
                and word in flushed[0][0] and flushed[1] == [])

            waiting, at_first, flushed, left, log, _w = run(
                build, send, flush_at=16 * 60.0)
            checks[f"{tag}: older than 15 minutes -> dropped, and the log "
                   f"says so"] = (
                waiting == 1 and flushed == [[], []] and left == 0
                and "too late to still be true" in log)

            # Still down at the first flush: it stays, and goes with
            # the second. One copy, not two.
            now_down = run(build, send, then="down", flushes=1)
            checks[f"{tag}: network still down at the flush -> it keeps "
                   f"waiting"] = (
                now_down[0] == 1 and now_down[2] == [[]]
                and now_down[3] == 1)

            # A late one is the fresh one with the line above it:
            # same title, same subject, same priority.
            _wt, _a, flushed, _l, _log, _w = run(build, send)
            _wt, fresh, _f, _l, _log, _w = run(build, send, at_send="up")
            same = False
            if len(flushed[0]) == 1 and len(fresh) == 1:
                same = _alike(cname, flushed[0][0], fresh[0])
            checks[f"{tag}: a late one is the fresh one with the delay "
                   f"line above it"] = same

    # Matrix: the resend goes out under the first try's transaction ID,
    # so a homeserver that did take the first one drops the second.
    for mname in ("Updates available", "Update result"):
        send, word = PLUGIN_SENDS[mname]
        _wt, at_first, flushed, _l, _log, wire = run(
            plugins["Matrix"], send, at_send="took")
        checks[f"Matrix, {mname.lower()}: sent again under the "
               f"transaction ID of the first try"] = (
            len(wire.urls) == 2 and wire.urls[0] == wire.urls[1]
            and "/send/m.room.message/" in wire.urls[0])
        # …and two different messages do not share one.
        _wt, _a, _f, _l, _log, w1 = run(plugins["Matrix"], send,
                                        at_send="up")
        _wt, _a, _f, _l, _log, w2 = run(plugins["Matrix"], send,
                                        at_send="up")
        checks[f"Matrix, {mname.lower()}: two messages have two "
               f"transaction IDs"] = (
            len(w1.urls) == 1 and len(w2.urls) == 1
            and w1.urls[0] != w2.urls[0])
        # Both forms say it is late.
        _wt, _a, flushed, _l, _log, _w = run(plugins["Matrix"], send)
        both = False
        if len(flushed[0]) == 1:
            body = json.loads(flushed[0][0].split("\n", 1)[1])
            both = (bool(re.match(DELAY + r"\n\n", body.get("body", "")))
                    and bool(re.match(r"<p>" + DELAY + r"</p>",
                                      body.get("formatted_body", ""))))
        checks[f"Matrix, {mname.lower()}: the plain and the HTML form "
               f"both start with the delay line"] = both

    # E-mail: a mail the server may have taken is held once, and the
    # next attempt the server takes is the last one.
    for mname in ("Updates available", "Update result"):
        send, word = PLUGIN_SENDS[mname]
        tag = f"E-mail, {mname.lower()}"
        waiting, at_first, flushed, left, log, _w = run(
            plugins["E-mail"], send, at_send="took", then="took",
            flushes=4)
        checks[f"{tag}: the line dies after the server took it, twice -> "
               f"two copies at most, then it is given up"] = (
            waiting == 1 and len(at_first) == 1
            and [len(f) for f in flushed] == [1, 0, 0, 0] and left == 0
            and "another attempt would not help" in log)
        ids = [re.search(r"Message-ID: (\S+)", x) for x in
               at_first + flushed[0]]
        checks[f"{tag}: …both under one Message-ID"] = (
            len(ids) == 2 and all(ids)
            and ids[0].group(1) == ids[1].group(1))
        subj = [re.search(r"Subject: (.+)", x) for x in
                at_first + flushed[0]]
        checks[f"{tag}: …and one subject, which is not the delay line"] = (
            len(subj) == 2 and all(subj)
            and subj[0].group(1) == subj[1].group(1)
            and "Delayed" not in subj[0].group(1))


def _alike(cname, late, fresh):
    """Two arrivals of one message: the late one is the fresh one with
    the delay line and a blank line above its body, and nothing else
    differs (a mail's Message-ID is new per message; Matrix carries the
    line in both of its forms)."""
    if cname == "Matrix":
        lhead, lbody = late.split("\n", 1)
        fhead, fbody = fresh.split("\n", 1)
        lbody, fbody = json.loads(lbody), json.loads(fbody)
        plain = re.fullmatch(DELAY + r"\n\n(.*)", lbody.pop("body", ""),
                             re.S)
        rich = re.fullmatch(r"<p>" + DELAY + r"</p>(.*)",
                            lbody.pop("formatted_body", ""), re.S)
        return bool(plain and rich and lhead == fhead
                    and plain.group(1) == fbody.pop("body", None)
                    and rich.group(1) == fbody.pop("formatted_body", None)
                    and lbody == fbody)
    if cname == "E-mail":
        late = re.sub(r"Message-ID: \S+", "", late)
        fresh = re.sub(r"Message-ID: \S+", "", fresh)
    # The blank line is two newlines in a raw body and two escaped ones
    # inside a JSON string.
    without, n = re.subn(DELAY + r"(?:\n\n|\\n\\n)", "", late)
    return n == 1 and without == fresh


def _telegram_not_held():
    """What Telegram does not hold, as the docs say it: a batch's status
    message, sent once."""
    _wt, at_first, flushed, left, log, _w = run(
        _telegram, lambda bot: bot.send_message(
            "Updating 1/3", auto=False, once=True))
    checks["Telegram: a batch's status message (one attempt) is not "
           "held"] = (_wt == 0 and at_first == [] and flushed == [[], []])
    _wt, at_first, flushed, left, log, _w = run(
        _telegram, lambda bot: bot.send_message(
            "Updating 1/3", auto=False, once=True), at_send="up")
    checks["…and with the network up it goes out"] = (
        _wt == 0 and len(at_first) == 1 and "Updating 1/3" in at_first[0])


# ── the docs ──────────────────────────────────────────────────────────
def docs_table():
    """The table under "When the network is down", as {channel:
    {message: cell}}, and the section's text."""
    doc = open(os.path.join(ROOT, "docs", "notifications.md"),
               encoding="utf-8").read()
    start = doc.index("## When the network is down")
    end = doc.find("\n## ", start + 5)
    sec = doc[start:end if end != -1 else len(doc)]
    rows = [[c.strip() for c in line.strip().strip("|").split("|")]
            for line in sec.splitlines() if line.strip().startswith("|")]
    if len(rows) < 3:
        return {}, sec
    head = rows[0][1:]
    out = {}
    for row in rows[2:]:
        out[row[0]] = dict(zip(head, row[1:]))
    return out, sec


def _docs(table):
    written, sec = docs_table()
    checks["docs: the section has the table, nine channels by four "
           "messages"] = (
        sorted(written) == sorted(table) and len(written) == 9
        and all(sorted(r) == sorted(MESSAGES) for r in written.values()))
    for cname in table:
        for mname in MESSAGES:
            says = (written.get(cname) or {}).get(mname)
            checks[f"docs: {cname}, {mname.lower()} reads as "
                   f"measured ({table[cname][mname]})"] = (
                says == table[cname][mname])
    checks["docs: no sentence about a known gap is left"] = (
        "not yet closed" not in sec and "gap is known" not in sec
        and "does not reach the retry queue" not in sec)
    # The three limits, read from the queue itself.
    checks["docs: the age limit is the queue's"] = (
        notify_retry.MAX_AGE_SECONDS == 900 and "15 minutes" in sec)
    checks["docs: the count limit is the queue's"] = (
        notify_retry.MAX_QUEUED == 20 and "20 messages" in sec)
    checks["docs: it says nothing is written to disk"] = (
        "Nothing is written to disk" in sec)
    checks["docs: the webhook's `delayed` field is named"] = (
        "`delayed`" in sec)


def main():
    m._TMP_ROOT = tempfile.mkdtemp(prefix="held-table-")
    try:
        table = measure()
        _the_five(table)
        _telegram_not_held()
        _refused_at_the_resend()
        _one_part_refused()
    finally:
        shutil.rmtree(m._TMP_ROOT, ignore_errors=True)
    _docs(table)

    width = max(len(c) for c in table)
    print("What is held when the network is down, as measured:")
    print("  " + " " * width + "  " + " | ".join(MESSAGES))
    for cname, row in table.items():
        print("  " + cname.ljust(width) + "  " + " | ".join(
            row[mname].center(len(mname)) for mname in MESSAGES))
    failed = 0
    for name, ok in checks.items():
        print(f"  {'PASS' if ok else 'FAIL'}  {name}")
        failed += not ok
    print(f"{len(checks) - failed}/{len(checks)} passed")
    if failed:
        print("FAIL")
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
