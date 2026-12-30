#!/usr/bin/env python3
"""Notifier bounded retry — Discord + Webhook (audit follow-up to v1.38.1).

The Telegram side got a retry in v1.38.1 after NotRetarded lost a
notification right after a self-update restart. Discord and the generic
webhook had the same structural gap (single urlopen with no retry), so they
now use a shared _post_json_with_retry helper: 3 attempts with 2s/4s
backoff on transient network errors, no retry on HTTP status codes (those
are the server's word, not a transient blip).

urllib + time.sleep mocked — no network, no real waits. Non-zero on failure.
"""
import sys, os, io, socket, time, types, urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import notifier as notifier_mod
from notifier import Notifier


def _cfg():
    return types.SimpleNamespace(
        discord_webhook="https://discord.example/hook",
        webhook_url="https://webhook.example/in",
        bot_label="")


class _Resp:
    def __init__(self, status=204): self.status = status
    def __enter__(self): return self
    def __exit__(self, *a): return False


# ── cards, results and the weekly report are held too ────────────────
# Until 3.0.0-beta.4 only plain text reached the retry queue. "Updates
# available", the result of an update and the weekly report are embeds
# on the two Discord channels and raw events on the webhook, and those
# were posted without a word to the queue: the network down at that
# moment meant the message was gone, while a crash alert on the same
# channel was held and sent again.
#
# Everything below goes through the channel's real send method, the real
# `post_json_with_retry` / `DiscordREST` and the real queue. The
# stand-ins are the network (`urlopen`, which all three channels end
# in), the sleeps and the queue's clock.

class _Net:
    """What the network does, and every body that got an answer."""

    def __init__(self):
        self.mode = "up"          # "up", "down", or an HTTP status
        self.fail_after = None    # go down after this many answers
        self.bodies = []

    def __call__(self, req, timeout=None):
        import json as _json
        if self.fail_after is not None \
                and len(self.bodies) >= self.fail_after:
            raise urllib.error.URLError("network is unreachable")
        if self.mode == "down":
            raise urllib.error.URLError("network is unreachable")
        if self.mode != "up":
            raise urllib.error.HTTPError(req.full_url, self.mode, "no", {},
                                         io.BytesIO(b"{}"))
        self.bodies.append(_json.loads(req.data.decode()))
        return _Answer()


class _Answer:
    status = 200

    def read(self):
        return b"{}"

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _held_cfg(**kw):
    base = dict(bot_label="", language="en", quiet_hours_start="",
                quiet_hours_end="", maintenance_mode=False)
    base.update(kw)
    return types.SimpleNamespace(**base)


def _held_channels():
    from notifiers.discord import DiscordNotifier
    from notifiers.discordbot import DiscordBotNotifier
    from notifiers.webhook import WebhookNotifier
    return {
        "discord": lambda: DiscordNotifier(_held_cfg(
            discord_webhook="https://discord.example/w",
            channel_discord_enabled=True)),
        "discordbot": lambda: DiscordBotNotifier(_held_cfg(
            discord_bot_token="tok", discord_bot_channel="123",
            channel_discordbot_enabled=True)),
        "webhook": lambda: WebhookNotifier(_held_cfg(
            webhook_url="https://hook.example/in",
            channel_webhook_enabled=True)),
    }


def _one_update(i=0):
    return {"name": f"plex{i}", "image": f"linuxserver/plex{i}:latest",
            "size": "1 GB", "created": "today"}


#: message -> (how it is sent, a word that only its payload carries,
#: what the queue's log calls it)
_HELD_MESSAGES = {
    "updates available": (
        lambda ch: ch.send_updates_available([_one_update()]), "plex0",
        "updates available"),
    "the result": (
        lambda ch: ch.send_update_result(
            "sonarr", "linuxserver/sonarr:latest", False, "pull failed"),
        "sonarr", "update result"),
    "the weekly report": (
        lambda ch: ch.send_weekly_report(
            {"successes": 3, "failures": 1}, "weekly words",
            {"title": "Seven days of updates",
             "description": "weekly words"}),
        "weekly words", "weekly report"),
}


def _held_run(build, send, at_send="down", flush_at=180.0, switch_off=False,
              fail_after=None):
    """One message into a network that is `at_send`, then one flush at
    `flush_at` seconds with the network back, then a second flush.

    Returns what was waiting after the send, what arrived at the send,
    what the first flush delivered, what the second one did, and the
    log."""
    import contextlib
    import notify_retry
    import discord_rest
    now = {"t": 0.0}
    q = notify_retry.RetryQueue(clock=lambda: now["t"], wall=lambda: 0.0)
    real_queue, notify_retry.queue = notify_retry.queue, q
    real_open = urllib.request.urlopen
    real_sleep = time.sleep
    real_rest = discord_rest.DiscordREST

    class _NoWait(real_rest):
        def __init__(self, token, **kw):
            kw["sleep"] = lambda *_a, **_k: None
            super().__init__(token, **kw)

    net = _Net()
    net.mode = at_send
    net.fail_after = fail_after
    urllib.request.urlopen = net
    time.sleep = lambda *_a, **_k: None
    discord_rest.DiscordREST = _NoWait
    log = io.StringIO()
    try:
        with contextlib.redirect_stdout(log):
            ch = build()
            send(ch)
            waiting = q.pending()
            at_first = list(net.bodies)
            net.mode, net.fail_after = "up", None
            if switch_off:
                setattr(ch.config, f"channel_{ch.name}_enabled", False)
            now["t"] = flush_at
            q.flush()
            first = net.bodies[len(at_first):]
            q.flush()
            second = net.bodies[len(at_first) + len(first):]
        return waiting, at_first, first, second, log.getvalue()
    finally:
        urllib.request.urlopen = real_open
        time.sleep = real_sleep
        discord_rest.DiscordREST = real_rest
        notify_retry.queue = real_queue


def _held_payload_checks(checks):
    import json as _json
    import re as _re
    for cname, build in _held_channels().items():
        for mname, (send, word, called) in _HELD_MESSAGES.items():
            tag = f"{cname}, {mname}"
            waiting, at_first, first, second, log = _held_run(build, send)
            flat = _json.dumps(first, ensure_ascii=False)
            checks[f"{tag}: network down at the send -> held"] = (
                waiting == 1 and at_first == [])
            checks[f"{tag}: …back at the flush -> it arrives once"] = (
                len(first) == 1 and word in flat and second == [])
            # The line alone, where the payload has room for it: above
            # the embed on Discord, a field of its own in the event.
            line = (first[0].get("delayed" if cname == "webhook"
                                 else "content") if first else None)
            checks[f"{tag}: …and says it is late, and from when"] = (
                len(first) == 1 and bool(_re.fullmatch(
                    r"⏳ Delayed 3m — could not be delivered when this "
                    r"fired\. It happened at \d\d:\d\d:\d\d\.",
                    str(line))))
            checks[f"{tag}: …and the log names the message"] = (
                f"delivered a held {cname} '{called}' message, 3m late"
                in log)

            # The network was fine: nothing is held, nothing says late.
            waiting, at_first, first, second, log = _held_run(
                build, send, at_send="up")
            checks[f"{tag}: network up -> sent once, nothing held, "
                   f"no delay line"] = (
                waiting == 0 and len(at_first) == 1 and first == []
                and "Delayed" not in _json.dumps(at_first))

            # Switched off while it waited: the switch wins.
            waiting, at_first, first, second, log = _held_run(
                build, send, switch_off=True)
            checks[f"{tag}: channel switched off before the flush -> "
                   f"not sent"] = (
                waiting == 1 and first == [] and second == []
                and "switched off while it waited" in log)

            # A refusal is an answer. Nothing to hold.
            waiting, at_first, first, second, log = _held_run(
                build, send, at_send=400)
            checks[f"{tag}: a 400 is not held"] = (
                waiting == 0 and first == [] and second == [])

            # Sixteen minutes: too late to still be true.
            waiting, at_first, first, second, log = _held_run(
                build, send, flush_at=16 * 60.0)
            checks[f"{tag}: older than 15 minutes -> dropped, and the "
                   f"log says so"] = (
                waiting == 1 and first == [] and second == []
                and "too late to still be true" in log)

    # Thirty updates are two Discord messages of 25 and 5. The first
    # arrived, the network went before the second: only the second is
    # sent again. A reader gets every container once.
    for cname in ("discord", "discordbot"):
        build = _held_channels()[cname]
        waiting, at_first, first, second, log = _held_run(
            build,
            lambda ch: ch.send_updates_available(
                [_one_update(i) for i in range(30)]),
            at_send="up", fail_after=1)
        names = [f["name"] for body in at_first + first
                 for e in body.get("embeds", []) for f in e["fields"]]
        checks[f"{cname}: the second of two parts is held alone"] = (
            waiting == 1 and len(at_first) == 1 and len(first) == 1)
        checks[f"{cname}: …and no container is shown twice"] = (
            len(names) == 30 and len(set(names)) == 30)
        checks[f"{cname}: …the late part carries the delay line, the "
               f"first does not"] = (
            len(first) == 1
            and "Delayed 3m" in (first[0].get("content") or "")
            and "Delayed" not in _json.dumps(at_first))

        # Neither part arrived: both go at the flush, in order, and
        # the line stands once, above the first.
        waiting, at_first, first, second, log = _held_run(
            build,
            lambda ch: ch.send_updates_available(
                [_one_update(i) for i in range(30)]))
        checks[f"{cname}: two parts held together arrive in order, the "
               f"delay line once"] = (
            waiting == 1 and at_first == [] and len(first) == 2
            and second == []
            and "(1/2)" in first[0]["embeds"][0]["title"]
            and "(2/2)" in first[1]["embeds"][0]["title"]
            and "Delayed 3m" in (first[0].get("content") or "")
            and not first[1].get("content"))

    # The embed itself is what it was: the delay line sits above it.
    waiting, at_first, first, second, log = _held_run(
        _held_channels()["discord"], _HELD_MESSAGES["the result"][0])
    _w, fresh, _f, _s, _l = _held_run(
        _held_channels()["discord"], _HELD_MESSAGES["the result"][0],
        at_send="up")
    checks["discord: the embed of a late result is the one a fresh "
           "result has"] = (
        len(first) == 1 and len(fresh) == 1
        and first[0].get("embeds") == fresh[0].get("embeds")
        and first[0].get("embeds"))

    # The webhook's event keeps every field; the line is one more.
    waiting, at_first, first, second, log = _held_run(
        _held_channels()["webhook"], _HELD_MESSAGES["the result"][0])
    _w, fresh, _f, _s, _l = _held_run(
        _held_channels()["webhook"], _HELD_MESSAGES["the result"][0],
        at_send="up")
    checks["webhook: a late event has the fields of a fresh one, and "
           "`delayed`"] = (
        len(first) == 1 and len(fresh) == 1
        and {k: v for k, v in first[0].items() if k != "delayed"}
        == fresh[0]
        and "Delayed 3m" in str(first[0].get("delayed")))

    # A text message is held exactly as before: the line in front of
    # the text, in `content` and in the `message` event.
    for cname, where in (("discord", "content"), ("discordbot", "content"),
                         ("webhook", "text")):
        waiting, at_first, first, second, log = _held_run(
            _held_channels()[cname],
            lambda ch: ch.send_message("plex crashed"))
        checks[f"{cname}: a held text still reads line, blank line, "
               f"text"] = (
            waiting == 1 and len(first) == 1 and second == []
            and str(first[0].get(where, "")).endswith("\n\nplex crashed")
            and "Delayed 3m" in str(first[0].get(where, "")))


def main():
    orig_urlopen = notifier_mod.urllib.request.urlopen
    orig_sleep = time.sleep
    notifier_mod.time.sleep = lambda *a, **k: None
    time.sleep = lambda *a, **k: None
    checks = {}
    try:
        n = Notifier(_cfg())

        # 1. transient timeout twice, success on 3rd attempt → returns status
        state = {"n": 0}
        def f1(req, timeout=None):
            state["n"] += 1
            if state["n"] < 3:
                raise socket.timeout("timed out")
            return _Resp(204)
        notifier_mod.urllib.request.urlopen = f1
        r = n._discord_post({"content": "x"})
        checks["discord: retries then succeeds on 3rd attempt"] = r == 204 and state["n"] == 3

        # 2. always timeouts → None after exactly 3 attempts
        state = {"n": 0}
        def f2(req, timeout=None):
            state["n"] += 1
            raise socket.timeout("timed out")
        notifier_mod.urllib.request.urlopen = f2
        r = n._discord_post({"content": "x"})
        checks["discord: gives up after 3 -> None"] = r is None and state["n"] == 3

        # 3. same for webhook
        state = {"n": 0}
        notifier_mod.urllib.request.urlopen = f2
        r = n._webhook_send("update_result", {"container": "x"})
        checks["webhook: gives up after 3 -> None"] = r is None and state["n"] == 3

        # 4. HTTP 4xx (bad request from server) → NOT retried
        state = {"n": 0}
        def f4(req, timeout=None):
            state["n"] += 1
            raise urllib.error.HTTPError("u", 400, "bad", {}, io.BytesIO(b""))
        notifier_mod.urllib.request.urlopen = f4
        r = n._discord_post({"content": "x"})
        checks["discord: HTTP 4xx not retried (server rejection)"] = r is None and state["n"] == 1

        state = {"n": 0}
        notifier_mod.urllib.request.urlopen = f4
        r = n._webhook_send("update_result", {"container": "x"})
        checks["webhook: HTTP 4xx not retried"] = r is None and state["n"] == 1

        # 5. first attempt already succeeds → NO retry, NO sleep
        state = {"n": 0}
        def f5(req, timeout=None):
            state["n"] += 1
            return _Resp(200)
        notifier_mod.urllib.request.urlopen = f5
        r = n._webhook_send("x", {"a": 1})
        checks["webhook: success on first attempt (no retry)"] = r == 200 and state["n"] == 1
    finally:
        notifier_mod.urllib.request.urlopen = orig_urlopen
        notifier_mod.time.sleep = orig_sleep
        time.sleep = orig_sleep

    # ── STOP: the three things about it that were only ever asserted ──
    # Each survived a revert with the whole suite green, which is how
    # they came to be written down here instead.
    import notify_retry as _nr

    # 1. Falsy. `flush` asks `if result:` first, so a truthy STOP would
    #    log "delivered a held message" for a mail that never arrived —
    #    the worst line a log can carry.
    checks["STOP is falsy, so nothing reads it as delivered"] = not _nr.STOP
    _q = _nr.RetryQueue(clock=lambda: 0.0, wall=lambda: 0.0)
    _log = []
    import builtins as _b
    _real_print = _b.print
    _b.print = lambda *a, **k: _log.append(" ".join(str(x) for x in a))
    try:
        _q.remember("ch", "alert", lambda t: _nr.STOP)
        _sent, _dropped = _q.flush()
    finally:
        _b.print = _real_print
    checks["…a STOPped message counts as dropped, never as sent"] = (
        (_sent, _dropped) == (0, 1))
    checks["…and the log does not claim it was delivered"] = (
        not any("delivered" in line for line in _log))

    # 2. It blocks its channel for the rest of the pass. A connection
    #    that takes a message and then dies is still a connection, and
    #    dialling nineteen more held alerts into it costs a timeout each.
    _q = _nr.RetryQueue(clock=lambda: 0.0, wall=lambda: 0.0)
    _tried = []
    _q.remember("ch", "first", lambda t: _tried.append(1) or _nr.STOP)
    for _i in range(5):
        _q.remember("ch", f"later {_i}", lambda t: _tried.append(1) or False)
    _q.flush()
    checks["a STOP blocks its channel for the rest of the pass"] = (
        len(_tried) == 1)
    checks["…while the messages behind it are kept, not lost"] = (
        _q.pending() == 5)

    # 3. …but a different channel still gets its turn in the same pass.
    _q = _nr.RetryQueue(clock=lambda: 0.0, wall=lambda: 0.0)
    _seen = []
    _q.remember("one", "a", lambda t: _seen.append("one") or _nr.STOP)
    _q.remember("two", "b", lambda t: _seen.append("two") or True)
    _q.flush()
    checks["…but another channel is not punished for it"] = _seen == ["one", "two"]

    # ── and a held message is not kept past its usefulness ────────
    # `MAX_AGE_SECONDS = 900`. A crash alert arriving two hours late is
    # not a late alert, it is a wrong one: the reader acts on something
    # that stopped being true while it sat in the queue. The constant
    # could be set to 999999 and nothing went red — debt entry, closed.
    #
    # The clock is handed in, so this is fifteen minutes of queue time
    # and no waiting. The boundary is written out rather than read from
    # `MAX_AGE_SECONDS`: a test that takes its expectation from the
    # thing it is testing moves with it, and the counter-probe said so
    # — setting the constant to 999999 left this green.
    _now = {"t": 0.0}
    _q = _nr.RetryQueue(clock=lambda: _now["t"], wall=lambda: _now["t"])
    _delivered = []
    _q.remember("ch", "three containers failed",
                lambda t: _delivered.append(t) or True)
    _now["t"] = 16 * 60          # the documented window is 15 minutes
    _sent, _dropped = _q.flush()
    checks["an alert older than the window is dropped, not sent late"] = (
        (_sent, _dropped) == (0, 1) and _delivered == [])

    # The counter-direction, and it is the one that matters: inside the
    # window it still goes. Without this the check above passes on a
    # queue that delivers nothing at all.
    _now = {"t": 0.0}
    _q = _nr.RetryQueue(clock=lambda: _now["t"], wall=lambda: _now["t"])
    _delivered = []
    _q.remember("ch", "three containers failed",
                lambda t: _delivered.append(t) or True)
    _now["t"] = 14 * 60
    _sent, _dropped = _q.flush()
    checks["…while one inside it is still delivered"] = (
        (_sent, _dropped) == (1, 0) and len(_delivered) == 1)

    # ── the cap holds on the way back in, too ─────────────────────
    # `remember` trims, but a flush takes the whole batch out and puts
    # the survivors back, and that path did not. The two overlap exactly
    # during an outage, which is the only time either of them does
    # anything: the sending thread hands in new alerts while the
    # scheduler thread is sitting on timeouts. Measured before this:
    # twenty held plus twenty arriving per pass reached 620 entries over
    # the fifteen-minute window, bounded by nothing but age.
    _q = _nr.RetryQueue(max_items=5, clock=lambda: 0.0, wall=lambda: 0.0)

    def _fails_and_another_arrives(_text):
        # What the other thread is doing while this send sits on a
        # socket. Not something a channel may do — it is modelled here
        # because the race is the point.
        _q.remember("other", "an alert that just happened", lambda t: False)
        return False

    for _i in range(5):
        _q.remember("ch", f"held {_i}", _fails_and_another_arrives)
    _b.print = lambda *a, **k: None
    try:
        _q.flush()
    finally:
        _b.print = _real_print
    checks["a flush cannot leave the queue over its cap"] = (
        _q.pending() <= 5)

    _held_payload_checks(checks)

    for k, v in checks.items():
        print(("  ✅" if v else "  ❌"), k)
    if not all(checks.values()):
        print("FAIL")
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
