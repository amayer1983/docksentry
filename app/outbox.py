#!/usr/bin/env python3
"""What the scheduler has to say, said on a thread of its own.

The scheduler's loop is the one thing in the process that runs on its own
no matter what else is configured: the cron pass, the disk check, the
container monitor, the weekly report, the retry of held notifications.
Every one of those sent its messages on that same thread, and a send is
not quick when a channel is down: a plugin tries three times, 15 s each
plus 2 s and 4 s between, so one message to one dead webhook holds the
caller for up to 51 s, and six configured channels for five minutes. In
that time the loop did nothing else — no monitor pass, no disk check, and
a cron minute that fell into it was missed.

So the loop hands its messages here and goes on. One worker, first in
first out, so a "host is down" still arrives before its "host is back"
and a crash alert before the next one. A send that raises is logged and
the worker carries on with the next.

Bounded, because a channel that stays down while the monitor keeps
finding things would otherwise grow this without end. Past `MAX_QUEUED`
the oldest message goes, and the log says so — the same rule as the
retry queue, for the same reason: the oldest is the one closest to no
longer being true.
"""

import collections
import threading

#: How many messages may wait for the worker at once.
MAX_QUEUED = 200


class Outbox:
    """One worker thread that runs posted sends in order."""

    def __init__(self, name="outbox", max_queued=MAX_QUEUED, log=print):
        self.name = name
        self.max_queued = max_queued
        self.log = log
        self._items = collections.deque()
        self._keys = set()
        self._busy = False
        self._cv = threading.Condition()
        self._thread = None

    def post(self, fn, *args, key=None, **kwargs):
        """Run `fn(*args, **kwargs)` on the worker, after everything
        posted before it. Returns at once.

        `key`, when given, makes the post a no-op while an earlier post
        with the same key is still waiting: the retry of held messages
        is asked for on every pass, and two of them queued behind a slow
        channel would only try the same dead network twice."""
        with self._cv:
            if key is not None and key in self._keys:
                return False
            if len(self._items) >= self.max_queued:
                gone = self._items.popleft()
                if gone[3] is not None:
                    self._keys.discard(gone[3])
                self.log(f"{self.name}: {self.max_queued} messages waiting, "
                         f"dropped the oldest")
            self._items.append((fn, args, kwargs, key))
            if key is not None:
                self._keys.add(key)
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._work, name=self.name, daemon=True)
                self._thread.start()
            self._cv.notify_all()
        return True

    def pending(self):
        """How many posts have not finished yet, the running one included."""
        with self._cv:
            return len(self._items) + (1 if self._busy else 0)

    def drain(self, timeout=None):
        """Wait until everything posted so far has run. True when it has,
        False when `timeout` seconds ran out first."""
        with self._cv:
            return self._cv.wait_for(
                lambda: not self._items and not self._busy, timeout)

    def _work(self):
        while True:
            with self._cv:
                while not self._items:
                    self._cv.wait()
                fn, args, kwargs, key = self._items.popleft()
                if key is not None:
                    self._keys.discard(key)
                self._busy = True
            try:
                fn(*args, **kwargs)
            except Exception as e:                          # noqa: BLE001
                self.log(f"{self.name}: a send failed: {e}")
            finally:
                with self._cv:
                    self._busy = False
                    self._cv.notify_all()
