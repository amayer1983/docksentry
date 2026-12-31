#!/usr/bin/env python3
"""A ping to an outside monitor while the scheduler's loop is running.

Docksentry watches containers, and nothing watches Docksentry: when the
process dies, or its loop stops going round, the alerts stop too, and
silence reads as "all is well". `HEARTBEAT_URL` is the way out for
anyone who runs an uptime monitor with a push check — healthchecks.io,
Uptime Kuma's push monitor, Better Stack and the like: the loop asks for
that URL every `HEARTBEAT_INTERVAL` seconds, and the monitor raises the
alarm when the pings stop.

Off unless the URL is set, in the environment or in the Web UI's
settings; a change there is followed at the loop's next round
(`follow`). A plain GET, because every one of those
services takes one. The ping comes from the loop itself, so it stops
when the loop stops, not only when the process does — but it is made on
a thread of its own, so a monitor that does not answer never holds the
loop up. While one ping is still waiting for its answer the next is
left out rather than stacked behind it.

The loop goes round every 30 seconds. A scheduled update pass runs on a
thread of its own since 3.0.0-beta.4 and no longer holds the loop, so
the pings go on beside it. Before that the grace period on the monitor's
side had to cover the longest pass. So that a pass that hangs still
shows outside, the loop stops pinging while one pass has been running
for more than two hours (`scheduler.PASS_OVERDUE`).

The URL usually carries the check's secret, so it is never printed
whole: the log names the scheme and the host.
"""

import http.client
import threading
import time
import urllib.parse
import urllib.request

import link_guard

#: How often the scheduler's loop goes round (`scheduler._run`), and with
#: it the chance to ping.
ROUND = 30

#: Bounds for HEARTBEAT_INTERVAL. The loop goes round every 30 s, so a
#: shorter interval would not be kept anyway.
MIN_INTERVAL = 30
MAX_INTERVAL = 86400
DEFAULT_INTERVAL = 60

#: How long one ping may take.
TIMEOUT = 10


def usable_url(url):
    """`url` stripped when it is an http(s) URL with a host, else ""."""
    url = (url or "").strip()
    if not url:
        return ""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return ""
    return url


def shown(url):
    """The part of `url` that may go into a log line."""
    try:
        parsed = urllib.parse.urlsplit(url)
        return f"{parsed.scheme}://{parsed.hostname}/…"
    except ValueError:
        return "(unreadable URL)"


class Heartbeat:
    """Pings `url` at most every `interval` seconds, off the caller's
    thread. `clock`, `open_url` and `spawn` are the environment, for
    tests: the monotonic clock, `urllib.request.urlopen`, and starting
    a thread."""

    def __init__(self, url, interval=DEFAULT_INTERVAL, *, clock=None,
                 open_url=None, spawn=None, log=print):
        self.url = url
        self.interval = interval
        self._clock = clock or (lambda: time.monotonic())
        self._open = open_url or (lambda *a, **k:
                                  urllib.request.urlopen(*a, **k))
        self._spawn = spawn or self._thread
        self.log = log
        self._last = None
        self._running = None
        #: Whether the last ping failed, so a monitor that is down costs
        #: one log line and one when it is back, not one a minute.
        self._failing = False

    @staticmethod
    def _thread(target):
        t = threading.Thread(target=target, name="heartbeat", daemon=True)
        t.start()
        return t

    def beat(self):
        """Called by the loop on every round. Starts a ping when one is
        due and none is still out. Never blocks, never raises."""
        try:
            now = self._clock()
            if self._last is not None and now - self._last < self.interval:
                return False
            running = self._running
            if running is not None and running.is_alive():
                return False
            self._last = now
            self._running = self._spawn(self._ping)
            return True
        except Exception as e:                              # noqa: BLE001
            self.log(f"Heartbeat could not start: {e}")
            return False

    def _ping(self):
        try:
            # The rule every address from the settings is held to before
            # a send: not to a cloud metadata service (`link_guard`).
            link_guard.check(self.url)
            req = urllib.request.Request(
                self.url, method="GET",
                headers={"User-Agent": "Docksentry heartbeat"})
            with self._open(req, timeout=TIMEOUT) as resp:
                status = getattr(resp, "status", 200)
            ok, why = 200 <= int(status) < 300, f"HTTP {status}"
        except http.client.InvalidURL:
            # Its message quotes the path, and the path is the secret.
            ok, why = False, "the URL holds characters that can't be sent"
        except Exception as e:                              # noqa: BLE001
            ok, why = False, str(getattr(e, "reason", "") or e)
        if ok and self._failing:
            self._failing = False
            self.log(f"Heartbeat: {shown(self.url)} answers again")
        elif not ok and not self._failing:
            self._failing = True
            self.log(f"Heartbeat ping to {shown(self.url)} failed: {why} — "
                     f"said once, until it answers again")


def startup_line(config):
    """The start-up log line: where the ping goes and how often, why a
    set HEARTBEAT_URL is not used, or "" while it is unset."""
    raw = (getattr(config, "heartbeat_url", "") or "").strip()
    if not raw:
        return ""
    beat = from_config(config)
    if beat is None:
        return ("Heartbeat: HEARTBEAT_URL is set but is not an http:// or "
                "https:// URL with a host — no pings are sent")
    # A ping goes out on the first round of the loop after the interval
    # is over, and the loop goes round every 30 s: an interval that is
    # not a multiple of that is rounded up (measured with the loop's
    # rounds stood in: 45 → 60 s, 61 → 90 s). Said, so the monitor's
    # period is set to what arrives.
    every = f"every {beat.interval} s"
    if beat.interval % ROUND:
        rounds = -(-beat.interval // ROUND) * ROUND
        every += (f" (the loop goes round every {ROUND} s, so in practice "
                  f"about every {rounds} s)")
    return (f"Heartbeat: pinging {shown(beat.url)} {every} "
            f"while the scheduler runs")


def from_config(config):
    """A `Heartbeat` for `config`, or None while HEARTBEAT_URL is unset
    or not an http(s) URL."""
    url = usable_url(getattr(config, "heartbeat_url", "") or "")
    if not url:
        return None
    try:
        interval = int(getattr(config, "heartbeat_interval", DEFAULT_INTERVAL)
                       or DEFAULT_INTERVAL)
    except (TypeError, ValueError):
        interval = DEFAULT_INTERVAL
    interval = max(MIN_INTERVAL, min(interval, MAX_INTERVAL))
    return Heartbeat(url, interval)


def setting(config):
    """What `config` says about the heartbeat, to compare."""
    return (getattr(config, "heartbeat_url", "") or "",
            getattr(config, "heartbeat_interval", DEFAULT_INTERVAL))


def follow(current, config, log=print):
    """`current` (a `Heartbeat` or None) brought in line with what
    `config` says now; the loop calls it when `setting` changes, so a
    URL or an interval saved in the Web UI is in effect without a
    restart."""
    want = from_config(config)
    if want is None:
        if current is not None:
            log("Heartbeat: off, no more pings")
        return None
    if current is not None and current.url == want.url:
        if current.interval != want.interval:
            current.interval = want.interval
            log(startup_line(config))
        return current
    if current is not None:
        # One ping at a time also across a change of address.
        want._running = current._running
    log(startup_line(config))
    return want
