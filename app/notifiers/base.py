#!/usr/bin/env python3
"""BaseNotifier interface + shared HTTP/formatting helpers.

Every notification channel (Discord, generic webhook, e-mail/SMTP, ntfy, …)
is a small self-contained subclass of :class:`BaseNotifier` living in its own
file under ``app/notifiers/``. The ``Notifier`` facade in ``app/notifier.py``
just iterates over the configured plugins — so a *new* channel is one new file
here, no edits to the dispatch code. That's v2 goal 1 ("neuer Kanal = eine
Datei").

The two helpers that used to sit on ``Notifier`` and are shared across
channels — the bounded POST-with-retry and the cross-channel version badge —
live here so the plugins stay tiny and behave identically.
"""

import json
import os
import link_guard
import notify_retry
import retry_after as _ra
import socket
import time
import urllib.error
import urllib.request



# Every redirect a channel meets is held to the same rule as the address
# it was sent to (once per process; see link_guard).
link_guard.install()


def open_url(req, timeout=15, schemes=("http", "https")):
    """`urllib.request.urlopen`, after the address passed `link_guard`.

    Raises `link_guard.LinkRefused` for an address a notification must
    not go to; a channel logs that as a refusal and does not retry.
    `schemes=None` is for Apprise, whose address is not an ordinary link
    and gets the metadata and link-local blocks only."""
    link_guard.check(req.full_url, schemes=schemes)
    return urllib.request.urlopen(req, timeout=timeout)


def _retry_after(err):
    """Seconds to wait from a 429, or None if the server did not say.

    Both spellings: the `Retry-After` header (seconds, or an HTTP date we
    do not attempt to parse) and Discord's JSON body, which carries a float
    and is the more precise of the two.
    """
    try:
        body = err.read()
        if body:
            import json as _json
            data = _json.loads(body)
            if isinstance(data, dict) and "retry_after" in data:
                return float(data["retry_after"])
    except Exception:
        pass
    try:
        raw = err.headers.get("Retry-After")
        return float(raw) if raw is not None else None
    except (AttributeError, TypeError, ValueError):
        return None

#: HTTP answers that mean "not now" rather than "no".
#:
#: The same distinction SMTP needed and did not have (#66): a relay
#: answering `450 Greylisted` is asking us to come back, and treating it
#: as a refusal threw the alert away. Over HTTP it is `429` — ntfy.sh
#: rate-limits free accounts, so this is an ordinary Tuesday, not an
#: exotic case — and the gateway family a reverse proxy emits while the
#: thing behind it restarts.
#:
#: `500` is deliberately NOT here. It can just as easily be a permanent
#: bug on the server, and a notification queue that retries it every
#: thirty seconds for a quarter of an hour is a loop against something
#: that will keep failing. `408` is the request timing out server-side,
#: which is the network by another name.
TEMPORARY_STATUS = (408, 429, 502, 503, 504)


def retryable_status(code):
    """Is this HTTP status worth another attempt in thirty seconds?"""
    try:
        return int(code) in TEMPORARY_STATUS
    except (TypeError, ValueError):
        return False


def post_json_with_retry(url, payload, headers, channel, on_network_failure=None):
    """POST a JSON body with bounded retry for transient network failures
    (timeout / connection error) — 3 attempts, 2s and 4s backoff. Same
    rationale as the Telegram retry in v1.38.1: right after a self-update
    restart the network can still be settling, and a single dropped
    notification is worse than a rare duplicate. HTTP status codes (2xx /
    4xx) return on the first attempt — retry only covers real network
    errors, not user config problems.

    `channel` is a label used only in the error log ("Discord webhook",
    "Webhook") so failures stay distinguishable.

    `on_network_failure` is called once, with no arguments, when the
    three attempts are spent on a real network error — or on an HTTP
    status that means "not now" (`TEMPORARY_STATUS`). That is the
    distinction the retry queue needs: a 400 is a no, an unreachable
    network is a not-yet, and so is a 429 (#66). It used to be called
    for the network only, so a rate-limited alert was dropped.
    """
    data = json.dumps(payload).encode()
    merged = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=merged, method="POST")
    slept = 0.0
    for attempt in range(3):
        try:
            with open_url(req) as resp:
                return resp.status
        except link_guard.LinkRefused as e:
            # A no, not a not-yet: nothing for the retry queue.
            print(f"{channel} error: {e}")
            return None
        except urllib.error.HTTPError as e:
            # 429 is the one status that IS transient, and it says so: the
            # server sends `Retry-After` precisely so a client can wait.
            # Treating it as terminal — which every channel did — dropped
            # the notification outright at the moment the service was
            # busiest, which is when a "3 containers failed to update"
            # message matters most (dc#255, dc#185).
            if e.code == 429 and attempt < 2:
                # One budget for the whole call, not one per attempt:
                # two answers of `Retry-After: 60` used to mean two
                # minutes on the scheduler's thread. And the value is
                # checked rather than trusted — `Retry-After: -1` went
                # into `time.sleep(-1)` and raised out of here.
                wait = _ra.usable_wait(_retry_after(e), slept)
                if wait is not None:
                    print(f"{channel}: rate limited, waiting {wait:.1f}s")
                    time.sleep(wait)
                    slept += wait
                    continue
            # A "not now" answer is handed to the retry queue rather than
            # dropped: the in-line waits above cover a rate limit that
            # clears in seconds, and this covers the one that does not,
            # plus the gateway family a proxy emits while the service
            # behind it comes back. Everything else: the server answered
            # and said no, and retrying an actual 400 or 403 just repeats
            # the same rejection.
            print(f"{channel} error: HTTP {e.code}")
            if retryable_status(e.code) and on_network_failure is not None:
                print(f"{channel}: holding it — that is a 'not now', not a 'no'")
                on_network_failure()
            return None
        except (urllib.error.URLError, socket.timeout, TimeoutError) as e:
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            print(f"{channel} error: {e}")
            if on_network_failure is not None:
                on_network_failure()
            return None
        except Exception as e:
            print(f"{channel} error: {e}")
            return None
    return None


def channel_setting(config, attr, env_var, default=""):
    """A channel setting: the saved value, else the environment.

    The four plugin channels (ntfy, Matrix, Apprise, Gotify) read
    `os.environ` directly until v2.4.0 — deliberately, so that a whole
    channel stayed one file, with the note that the reader could move
    "when the Web UI gains an ntfy field later". This is later: they have
    fields on the Connections page now.

    `config` wins because that is where both values meet once the
    attribute exists — `Config.from_env` seeds it from the variable and
    `_load_persistent` lays the saved value over it, the same precedence
    every other setting has had for years. The environment is consulted
    only when the attribute is absent altogether: a bare namespace in a
    test, or a caller older than this change. So nothing that worked
    before stops working, and `None` is the signal for "nobody has heard
    of this setting" rather than "it is empty".
    """
    value = getattr(config, attr, None)
    if value is None:
        value = os.environ.get(env_var, default)
    return value


def version_str(u):
    """`v_old → v_new` when both are known and differ, else the single
    known version, else "". Mirrors the Telegram badge (#44) so Discord /
    webhook / e-mail show the same version info."""
    old = (u.get("old_version") or "").strip()
    new = (u.get("new_version") or "").strip()
    if old and new and old != new:
        return f"v{old} → v{new}"
    v = old or new
    return f"v{v}" if v else ""


class BaseNotifier:
    """Interface every channel implements.

    A channel is constructed once with the app ``config``; the facade then
    asks :meth:`configured` whether it's active and, if so, forwards the same
    payloads the public API has always carried. Failures must stay contained
    — a channel never raises into the facade (the facade also guards each call
    best-effort, but channels should log-and-return on their own errors, as
    the network/SMTP helpers already do).
    """

    #: Short, stable channel name — used in log labels and the registry.
    name = "base"

    #: Dispatch order within the facade. Lower runs first. Keeps the existing
    #: Discord → webhook → SMTP ordering stable; new channels append after.
    order = 100

    def __init__(self, config):
        self.config = config

    #: Every config attribute this channel reads. Used to isolate one
    #: channel for a test send, and to know what "clear it" means.
    OWNS = ()

    #: `(attribute, i18n key)` for each value the channel cannot work
    #: without. Drives the default `missing()`, which is what the page
    #: uses to say *why* a channel is not active instead of leaving
    #: someone to guess. A channel whose requirement is not a flat list
    #: — ntfy accepts a topic URL *or* a server plus a topic — overrides
    #: `missing()` and leaves this empty.
    REQUIRES = ()

    def setting(self, attr, env_var, default=""):
        """This channel's `channel_setting`, for readability in methods."""
        return channel_setting(self.config, attr, env_var, default)

    # ── channel activation ───────────────────────────────────────────
    def configured(self):
        """True when this channel has everything it needs to send."""
        raise NotImplementedError

    @property
    def enabled(self):
        """The switch, independent of whether the channel is complete.

        Defaults to on, so an install that upgrades into this keeps every
        channel it had. Its whole point is turning a *working* channel off
        for a while without clearing its settings — which, for the five
        channels whose credentials are write-only in the interface, would
        mean fetching a token again to turn it back on.
        """
        return bool(getattr(self.config, f"channel_{self.name}_enabled", True))

    def active(self):
        """Switched on AND complete — the only state that sends anything.

        Kept apart from `configured()` on purpose. The page has to be able
        to say "off" and "incomplete" differently, because they need
        different things done about them, and a single boolean answers
        neither question.
        """
        return self.enabled and self.configured()

    def missing(self):
        """Attributes from REQUIRES that are empty, in declaration order."""
        out = []
        for attr, key in self.REQUIRES:
            value = getattr(self.config, attr, None)
            if value is None or not str(value).strip():
                out.append(key)
        return out

    # ── payloads (same shapes the facade has always dispatched) ──────
    def send_updates_available(self, updates):
        """Notify about a list of available updates."""

    def send_update_result(self, name, image, success, detail="", source_url=""):
        """Notify about one completed update (success or failure)."""

    def send_message(self, text):
        """Send a plain-text notification."""

    def send_weekly_report(self, stats, text, embed=None):
        """The weekly report, in whatever shape this channel prefers.

        Plain text by default, which is right for every channel that has
        no richer form. Discord overrides it with its embed and the
        generic webhook with its JSON event.

        It exists because the report used to write its own list of
        recipients: Telegram, the Discord webhook, the generic webhook,
        and nothing else. Every channel added since — e-mail, ntfy,
        Gotify, Matrix, Apprise, the Discord bot channel — was simply
        absent from that list, and worse, the list read `discord_webhook`
        rather than asking whether the channel was *on*, so a switched-off
        webhook still got the report (#59, @NotRetarded).

        `embed` arrives pre-built rather than assembled here, because it
        needs the translator and the translated strings live with the
        report, not with the transport.
        """
        self.send_message(text)

    # ── a message that is not the plain text, held like one ──────────
    @staticmethod
    def _late(delay_line, body):
        """`body` with the queue's delay line above it, as a held text
        has it: the line, a blank line, the message. Unchanged without
        a line, so a fresh message is what it always was."""
        return f"{delay_line}\n\n{body}" if delay_line else body

    @staticmethod
    def _outcome(reached, answered):
        """What one attempt came to, as the retry queue reads it: False
        for "not now" (`reached` is False: no answer, a temporary
        status), True for delivered, `notify_retry.STOP` for a no
        (`answered` falsy or None). A no is not held, and on a resend
        it must not count as delivered either: the queue logs STOP as
        given up."""
        if not reached:
            return False
        return True if answered else notify_retry.STOP

    def _try_or_hold(self, send, what):
        """Send now; what the network kept back goes to the retry queue.

        For "updates available" and the result of an update on the
        channels that send them as a title and a body of their own.
        They used to be posted without a word to the queue, so the
        network down at that moment meant the message was gone, while
        a crash alert on the same channel was held.

        `send(delay_line="")` is the channel's own closure. It returns
        False only for "not now" (no answer, a temporary status); a
        refusal is an answer (`STOP`, see `_outcome`) and is not held. `what` is what the log
        calls the message. The switch is asked again at delivery, as
        for a text.
        """
        if send() is False:
            print(f"{self.name} send failed — holding the message "
                  f"({what}) for redelivery")
            notify_retry.remember(self.name, what, send,
                                  still_wanted=lambda: self.enabled,
                                  payload=True)

    # ── shared helpers (so subclasses read as one line) ──────────────
    @staticmethod
    def version_str(u):
        return version_str(u)

    def _bot_label(self):
        return (getattr(self.config, "bot_label", "") or "").strip()
