#!/usr/bin/env python3
"""Cron-like scheduler for periodic update checks."""

import json
import os
import threading
import time
from datetime import datetime, timedelta
from errfmt import clip, human
from i18n import get_translator


# Markers older than this are considered stale (a previous self-update
# crashed before the new container could pick up the deferred check) and
# get silently discarded.
_DEFERRED_CHECK_TTL = timedelta(hours=1)

#: What `Scheduler._tick` did with its cron minute, and so what `_run`
#: does next: go on with the round, skip the rest of it (maintenance), or
#: leave the loop (a self-update was applied and this process is about to
#: be replaced). TICK_SKIPPED is a minute that found another pass
#: running and did nothing; the round goes on as after a pass.
TICK_RAN = "ran"
TICK_MAINTENANCE = "maintenance"
TICK_RESTARTING = "restarting"
TICK_SKIPPED = "skipped"
TICK_STARTED = "started"


def _dow_matches_seven(pattern):
    """Whether a day-of-week pattern matches Sunday written as `7`.

    Cron accepts both `0` and `7` for Sunday. The main matcher compares
    against 0, so this covers the other spelling — including `1-7`, which
    means Monday-through-Sunday and would otherwise exclude the one day it
    names explicitly.
    """
    pattern = (pattern or "").strip()
    if pattern in ("*", ""):
        return False
    for piece in pattern.split(","):
        piece = piece.strip().split("/")[0]
        if piece.isdigit() and int(piece) == 7:
            return True
        if "-" in piece:
            try:
                start, end = (int(x) for x in piece.split("-", 1))
            except (ValueError, TypeError):
                continue
            if start <= 7 <= end:
                return True
    return False


def cron_matches(expr, now):
    """Return True if the 5-field cron `expr` would fire at the datetime
    `now` (minute-precision). Supports `*`, `*/n`, exact values, ranges
    `a-b`, range+step `a-b/n`, and comma lists `a,b,c`.

    Extracted from Scheduler._matches_cron in v1.20.0 so the Web UI
    settings page can preview "next 3 ticks" for a freshly-typed
    schedule without instantiating a Scheduler.
    """
    parts = (expr or "").split()
    if len(parts) != 5:
        return False
    # Cron counts weekdays from SUNDAY (0=Sun … 6=Sat, and 7 is Sunday
    # again); Python's weekday() counts from Monday. Feeding weekday()
    # straight into the matcher shifted every day-of-week schedule one day
    # late — `0 9 * * 1` meant Monday and fired on Tuesday, including the
    # Web UI's own shipped "Weekly (Mondays 9 AM)" preset — and `7` never
    # matched anything at all, so a perfectly valid Sunday schedule simply
    # never ran. Measured across a full week before fixing. (wud#410, found
    # by sweeping comparable tools' bug histories.)
    dow = (now.weekday() + 1) % 7
    fields = [
        (parts[0], now.minute),
        (parts[1], now.hour),
        (parts[2], now.day),
        (parts[3], now.month),
        (parts[4], dow),
    ]
    for i, (pattern, value) in enumerate(fields):
        if pattern == "*":
            continue
        # Sunday answers to both 0 and 7, so a pattern written either way —
        # including inside a range like `1-7` — has to match.
        if i == 4 and dow == 0 and _dow_matches_seven(pattern):
            continue
        try:
            if "/" in pattern and "-" in pattern.split("/")[0]:
                range_part, step_part = pattern.split("/", 1)
                start, end = range_part.split("-")
                step = int(step_part)
                if not (int(start) <= value <= int(end)):
                    return False
                if (value - int(start)) % step != 0:
                    return False
                continue
            if pattern.startswith("*/"):
                step = int(pattern[2:])
                if value % step != 0:
                    return False
                continue
            if "," in pattern:
                # By number, not as text: `01,05` and `08,20` are what
                # validate_cron takes (int()), so they have to fire.
                # An element that is not a number is skipped, the numbers
                # next to it still count (as before; the environment path
                # does not run validate_cron).
                nums = [int(v) for v in pattern.split(",") if v.strip().isdigit()]
                if value not in nums:
                    return False
                continue
            if "-" in pattern:
                start, end = pattern.split("-")
                if not (int(start) <= value <= int(end)):
                    return False
                continue
            if int(pattern) != value:
                return False
        except (ValueError, IndexError):
            return False
    return True


def validate_cron(expr):
    """Validate a 5-field cron expression. Returns (ok, error_message).

    Mirrors the parsing logic in `cron_matches` — if any field would
    raise ValueError there at runtime, validation fails here, and so
    does a step of 0 (`*/0`, `1-5/0`), which `cron_matches` divides by.
    Until 3.0 that one passed here and ended the scheduler thread with a
    ZeroDivisionError on its next round (measured). The Web UI asks it on
    save, in Settings and in the setup wizard, `config.check_setting` on
    loading settings.json. Empty / blank expressions are rejected (cron
    is required).

    A value outside its field's range (minute 61, hour 25, month 13) and
    a range written backwards (`5-1`) are turned away as well: such a
    schedule never fires, and until now it was saved without a word
    (measured: `61 * * * *` and `0 25 * * *` both answered (True, None)).
    Day-of-week takes 0-7, as `cron_matches` does (0 and 7 are Sunday).
    """
    if not expr or not expr.strip():
        return False, "empty"
    parts = expr.strip().split()
    if len(parts) != 5:
        return False, f"need 5 space-separated fields, got {len(parts)}"

    field_names = ("minute", "hour", "day-of-month", "month", "day-of-week")
    bounds = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
    for name, pattern, (lo, hi) in zip(field_names, parts, bounds,
                                       strict=True):
        if pattern == "*":
            continue

        def _in_range(v):
            if not lo <= int(v) <= hi:
                raise ValueError("out of range")

        try:
            if "/" in pattern and "-" in pattern.split("/")[0]:
                range_part, step_part = pattern.split("/", 1)
                start_s, end_s = range_part.split("-")
                _in_range(start_s); _in_range(end_s)
                if int(start_s) > int(end_s):
                    raise ValueError("backwards")
                if int(step_part) == 0:
                    raise ValueError("step 0")
            elif pattern.startswith("*/"):
                if int(pattern[2:]) == 0:
                    raise ValueError("step 0")
            elif "," in pattern:
                for v in pattern.split(","):
                    _in_range(v)
            elif "-" in pattern:
                start_s, end_s = pattern.split("-")
                _in_range(start_s); _in_range(end_s)
                if int(start_s) > int(end_s):
                    raise ValueError("backwards")
            else:
                _in_range(pattern)
        except (ValueError, IndexError):
            return False, f"invalid {name} field: {pattern!r}"

    return True, None


def cron_next_ticks(expr, count=3, after=None, max_minutes=60 * 24 * 366):
    """Return the next `count` datetime ticks that match the cron
    expression starting from `after` (default: now), capped at
    `max_minutes` of look-ahead. Returns fewer results than `count` if
    the cap is hit. Returns an empty list when the expression is
    malformed.

    Used by the Settings page schedule-editor preview (Bundle 2).
    """
    if after is None:
        after = datetime.now()
    # Round up to the next whole minute and start there
    cursor = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    out = []
    steps = 0
    while len(out) < count and steps < max_minutes:
        if cron_matches(expr, cursor):
            out.append(cursor)
        cursor += timedelta(minutes=1)
        steps += 1
    return out


def _told_ok(r):
    """Whether one reply of a queued scheduled cleanup goes out to the
    channels (C1): the prune's own text when it worked, and what the
    queue says instead of pruning (gate failed, host left out, dropped).
    Not a prune that broke (`cleanup_error`): that stays in the log, as
    in 2.x."""
    if r.text:
        return bool(r.ok)
    return r.key != "cleanup_error"


def _disk_size(n_bytes, always_gb=False):
    """A size as the disk warning writes it (base 1024): GB with one decimal
    from 0.1 GB up, whole MB below. `always_gb` is for the free space, which
    is GB however little is left."""
    gib = n_bytes / (1024 ** 3)
    if always_gb or gib >= 0.1:
        return f"{gib:.1f} GB"
    return f"{n_bytes / (1024 ** 2):.0f} MB"


class _PutBack:
    """What one walk over the hosts keeps of the batches that found the
    update lock held: `handle_autoupdates` puts them here instead of
    skipping them, and the walk tries each once more after its last host
    (`Scheduler._try_again`). `waited` is how many seconds this walk has
    waited behind a cleanup's prune so far, all hosts together; `asked`
    is, for the batch being tried again, whose major update waited for a
    confirmation when it was put back."""

    def __init__(self):
        self.batches = []
        self.waited = 0.0
        self.asked = ()

    def back(self, updates, checker, asked=()):
        self.batches.append((updates, checker, frozenset(asked)))


class _OnePass:
    """The guard for "a pass over the hosts is running", with the time
    it began.

    Two things start a pass: the cron minute, which the loop hands to a
    worker thread (`Scheduler._tick`), and the check resumed after a
    self-update, on a thread of its own.
    `_resumed_minute` keeps them apart for the minute the process
    started in and no longer: measured before beta.4, a resumed pass
    still inside a host's check when the next cron minute came had the
    cron pass check the same host beside it. A pass takes this before it
    walks and lets it go on every way out; nobody waits for it, and a
    pass that does not get it does not run.

    The time is handed in with the take, on whatever clock the caller
    reads (`Scheduler._clock`, a monotonic one), and comes back with the
    pass that runs."""

    def __init__(self):
        self._lock = threading.Lock()
        self._running = None

    def take(self, what, now):
        """`what` begins at `now` if no pass runs: None then, else
        `(what, began)` of the pass that does. Never waits."""
        with self._lock:
            if self._running is not None:
                return self._running
            self._running = (what, now)
            return None

    def let_go(self):
        """The pass that took it is over."""
        with self._lock:
            self._running = None

    def running(self):
        """`(what, began)` of the pass that runs, or None."""
        with self._lock:
            return self._running


#: A pass that has run longer than this silences the heartbeat until it
#: ends, so that a pass that hangs shows at the outside monitor. Two
#: hours, fixed, and said in the docs.
PASS_OVERDUE = 7200


def _still_running(held, now):
    """The log's words for the pass a refused one found running."""
    what, began = held
    return f"{what} is still running (began {int(now - began)} s ago)"


class Scheduler:
    def __init__(self, config, checker, bot, hosts=None, engine=None):
        self.config = config
        # The update engine, for the end-of-pass work in _after_tick.
        # main.py passes it; without one the bot's is used, so a caller
        # that still builds the scheduler with three arguments gets the
        # same engine Telegram already holds.
        self.engine = (engine if engine is not None
                       else getattr(bot, "engine", None))
        # The local host's checker. Disk space, cleanup and the monitor are
        # about the machine Docksentry runs on, so they stay on this one
        # even when several hosts are managed.
        self.checker = checker
        self.bot = bot
        # Every managed host (#7). None → single-host, and the loop below
        # runs exactly once against `checker`, i.e. unchanged behaviour.
        self.hosts = hosts
        self.running = False
        self.thread = None
        # In-memory fallbacks so a failed state-file write (e.g. a full disk —
        # exactly when these alerts matter most) can't cause the same report
        # to fire over and over. They persist for the process lifetime and
        # reset on restart. See _run / _check_disk_space.
        self._weekly_sent_date = None
        self._disk_warned_at = None
        # What the loop has to say goes out on a thread of its own (S8):
        # see `outbox.py` and `_post`.
        import outbox
        self._outbox = outbox.Outbox("scheduler outbox")
        # A ping to an outside monitor on every round of the loop, when
        # HEARTBEAT_URL is set (`heartbeat.py`).
        import heartbeat
        self._heartbeat = heartbeat.from_config(config)
        # The setting it was built from: the loop builds it anew only when
        # this changes (`_beat`).
        self._heartbeat_from = heartbeat.setting(config)
        # Whether the pings are held back for a pass that runs too long,
        # so that this is logged once when it begins and once when it ends.
        self._heartbeat_held = False
        # One pass over the hosts at a time (`_OnePass`): the cron pass
        # and the resumed pass both take it. `_clock` is what the guard's
        # times are read from; a test hands in its own.
        self._clock = time.monotonic
        self._pass = _OnePass()
        # The cron minute's pass runs on a worker thread (`_tick` starts
        # it, `_run_pass` is what it runs); `_worker` is the last one
        # started. `_restarting` is how a pass that applied a self-update
        # tells the loop to end.
        self._worker = None
        self._restarting = False
        # Set by `main` on a self-update restart, where it says no start
        # line of its own (`_resume_deferred_check`).
        self.restart_unannounced = False

    #: How long a stop waits for messages that are still on their way.
    STOP_GRACE = 5.0

    #: How long the loop waits for a pass it started to take its hold on
    #: the queue (`_tick`). The worker's first step, so this is reached
    #: only by a thread that was not given a turn.
    PASS_HOLD_WAIT = 10.0

    def _post(self, fn, *args, key=None):
        """Run `fn(*args)` on the scheduler's outbox, or right here on a
        scheduler built without `__init__` (several procedures build one
        that way to drive a single method).

        A send that waits for a dead channel waited with the loop: one
        plugin gives it three tries of 15 s, and six dead channels held
        the loop for minutes — no monitor pass, no disk check, and a cron
        minute in between was missed. `key` keeps a second post of the
        same kind from queuing behind one that is still waiting."""
        box = getattr(self, "_outbox", None)
        if box is None:
            return fn(*args)
        box.post(fn, *args, key=key)
        return None

    def _host_failed(self, host_name, err):
        """Tell somebody a host dropped out — once, not every night.

        The scheduled check used to `print` this and stop there, while the
        manual `/check` sent a message. Backwards: the unattended run is
        the one nobody is watching. @famewolf added two hosts, the SSH
        from inside the container could not authenticate, and his nightly
        check quietly covered one machine out of three — with the reason
        sitting in a container log he had no reason to open (#2).

        Once per host per outage, and again when it comes back. A message
        every night about the same dead box is a message people learn to
        ignore, which is the same defect in a different coat.
        """
        state = getattr(self, "_host_failures", None)
        if state is None:
            state = self._host_failures = {}
        if host_name in state:
            return
        state[host_name] = clip(err)
        # If we can say *why* the connection was refused, say it here —
        # this message is the one somebody reads at 18:00 when nothing
        # updated, and "Permission denied (publickey)" is right and
        # useless on its own (#2).
        # Every failure here is a fresh one: since F1 the pass asks every
        # host, also one in its cooldown (`_check_host`), so there are no
        # remembered words to tell apart from a read's next try.
        detail = human(err, self.bot.t)
        host = None
        try:
            import hostdiag
            endpoint = ""
            for h in (self.hosts or ()):
                if getattr(h, "name", None) == host_name:
                    host = h
                    endpoint = getattr(h, "endpoint", "") or ""
                    break
            extra = hostdiag.hint(endpoint, err, t=self.bot.t)
            if extra:
                detail += "\n\n" + extra
        except Exception:
            extra = ""
        full = self.bot.t("host_check_failed", host=host_name or "local",
                          error=detail)
        # A host that did not answer at all is one sentence in Telegram,
        # like in the chats (UX5); the raw words are in the log line
        # `_walk_hosts` printed, and `/hosts check` shows them. No next try: the
        # scheduler's next try is the next scheduled check, whatever the
        # cooldown a read would see (`_check_host`). The other channels
        # have no `/hosts check`, so they keep the full alert with the
        # reason. A host that answered
        # and failed otherwise keeps its words everywhere.
        import container_flags
        if container_flags.host_lost(err):
            import types
            import hosts as hostslib
            who = host if host is not None else types.SimpleNamespace(
                name=host_name or "local", is_local=not host_name)
            self._tell(hostslib.dead_words(who, err, self.bot.t, log=False)
                       + ("\n\n" + extra if extra else ""), others=full)
            return
        self._tell(full)

    def _host_recovered(self, host_name):
        state = getattr(self, "_host_failures", None) or {}
        if host_name not in state:
            return
        state.pop(host_name, None)
        self._tell(self.bot.t("host_check_recovered",
                              host=host_name or "local"))

    def _tell(self, text, others=None):
        """Every channel, not just Telegram — a host dropping out is not
        a Telegram-only fact. `others` is what the channels other than
        Telegram get instead of `text` (`Broadcast.tell`)."""
        # `Broadcast.tell`, which is exactly what the two calls that
        # used to stand here were: Telegram without `auto` (so past the
        # quiet gate) and the plugins marked urgent (so past theirs).
        # Written out by hand it was a place where the next line added
        # could forget its second half. That is the shape behind #57 and
        # #61, and `main.py` counts three occasions where an unattended
        # message went to Telegram alone.
        try:
            seam = getattr(self.bot, "broadcast", None)
            if seam is not None:
                if others is None:
                    seam.tell(text)
                else:
                    seam.tell(text, others=others)
            else:
                # No seam wired in — only outside `main.py`, but then the
                # fallback has to do BOTH legs, or it quietly becomes the
                # Telegram-only reporting this whole release removed.
                if getattr(self.bot, "enabled", False):
                    self.bot.send_message(text)
                notifier = getattr(self.bot, "notifier", None)
                if notifier is not None and notifier.has_channels():
                    if others is not None:
                        text = others
                    notifier.send_message(text, urgent=True)
        except Exception as e:
            print(f"Could not report the host state change: {e}")

    def _checkers(self):
        """(checker, host_name) for every managed host, local first.

        The body of this moved to `hosts.host_checkers` once it turned out
        that this class was the only thing in the process that knew how to
        walk every host — so the scheduled check covered a whole estate
        and the two manual ones covered the local machine and said
        nothing. Which hosts those are is `container_flags.targets_for`'s
        answer to a read with no host named, the one /check gets in the
        chats (`HostRegistry.checkers`). Kept as a method because the call
        sites below read better for it, and because it is what the
        scheduler tests reach for.
        """
        from hosts import host_checkers
        return host_checkers(self.hosts, self.checker)

    def _pending_full_said(self, value):
        """Hand the bot this pass's memory of what it already said about
        a full disk (None: none). A bot that cannot carry it says it
        every time, as before."""
        try:
            self.bot._pending_full_said = value
        except (AttributeError, TypeError):
            pass

    def _put_back(self, value):
        """Hand the bot this walk's place for batches that found the lock
        held (None: none). A bot that cannot carry it skips them at
        once, as before."""
        try:
            self.bot._auto_put_back = value
        except (AttributeError, TypeError):
            pass

    def _try_again(self, put, seen, *, what, scheduled):
        """The second and last try for every batch this walk put back,
        in the walk's order; returns what they auto-updated.

        By now the walk's other hosts are checked and updated, which is
        the time a queued update that was running had to finish. Nothing
        waits here except for a cleanup's prune, and that within one
        limit for the whole walk (`claim_update_behind_prune`); a lock
        still held is the "skipped" the first try used to say. A batch
        that raises is that host's error, as in the walk. No host is
        checked after these, so a failure on the last container of the
        last batch goes out with the pass's closing line; one of an
        earlier batch is said before the next batch runs, and the pass
        is told so before each batch (`auto_pass_goes_on`: another one
        follows when this is not the last)."""
        batches, put.batches = put.batches, []
        applied = 0
        for i, (updates, host_checker, asked) in enumerate(batches):
            host_name = next((n for c, n in seen if c is host_checker), None)
            put.asked = asked
            goes_on = getattr(self.bot, "auto_pass_goes_on", None)
            try:
                if goes_on is not None:
                    goes_on(lambda i=i, n=len(batches): i + 1 < n)
                done = self.bot.handle_autoupdates(updates, host_checker,
                                                   again=put)
                applied += done or 0
            except Exception as e:
                where = f" on {host_name}" if host_name else ""
                print(f"{what} error{where}: {e}")
                if scheduled:
                    self._post(self._host_failed, host_name, e)
        return applied

    def _walk_hosts(self, check, *, what, scheduled):
        """`check(checker, host_name)` on every host of `_checkers()`, one
        after the other, and each host's updates to `handle_autoupdates`
        before the next host is checked. The walk of both passes: the
        cron minute's (`_tick`) and the one resumed after a self-update.

        One unreachable or misbehaving host must not stop the others from
        being checked (#7): its error is logged as `what` and the walk
        goes on down the list. `scheduled` is the cron pass: it counts
        what was auto-updated (the return value, for the cleanup after
        it) and tells the channels when a host drops out and when it is
        back. The resumed pass only logs, as it always has.

        A host's batch that finds the update lock held is put back and
        tried once more after the last host (`_try_again`).
        """
        # One pass's worth of "already said": the full-disk sentence of
        # `handle_autoupdates` is the same for every host, so it is said
        # once per walk.
        self._pending_full_said(set())
        put, seen = _PutBack(), []
        self._put_back(put)
        try:
            applied = 0
            # The host list is read one host at a time, as it always was: a
            # list that fails after its first host still has that host's pass.
            # Whether another host follows is only asked when a batch ends
            # (`more`), by reading one host ahead.
            source = iter(self._checkers())
            ahead = []

            def more():
                if not ahead:
                    try:
                        ahead.append(("host", next(source)))
                    except StopIteration:
                        ahead.append(("end", None))
                    except Exception as e:                      # noqa: BLE001
                        ahead.append(("error", e))
                return ahead[0][0] == "host"

            while True:
                if ahead:
                    kind, item = ahead.pop()
                    if kind == "end":
                        break
                    if kind == "error":
                        raise item
                else:
                    try:
                        item = next(source)
                    except StopIteration:
                        break
                host_checker, host_name = item
                seen.append((host_checker, host_name))
                try:
                    updates = check(host_checker, host_name)
                    if updates:
                        # Whether another host follows decides when a failure
                        # on this one's last container is said (live_status).
                        goes_on = getattr(self.bot, "auto_pass_goes_on", None)
                        if goes_on is not None:
                            goes_on(more)
                        done = self.bot.handle_autoupdates(updates, host_checker)
                        if scheduled:
                            applied += done or 0
                    # If no updates, stay quiet (--quiet behavior)
                    if scheduled:
                        self._post(self._host_recovered, host_name)
                except Exception as e:
                    # One unreachable or misbehaving host must not stop the
                    # others from being checked (#7) — report it and carry
                    # on down the list.
                    where = f" on {host_name}" if host_name else ""
                    print(f"{what} error{where}: {e}")
                    if scheduled:
                        self._post(self._host_failed, host_name, e)
            again = self._try_again(put, seen, what=what,
                                    scheduled=scheduled)
            if scheduled:
                applied += again
            return applied
        finally:
            try:
                if put.batches:
                    # The walk is leaving on an error (a host list that
                    # broke after its first hosts): what those put back
                    # still gets its second try, or its "skipped".
                    self._try_again(put, seen, what=what,
                                    scheduled=scheduled)
            finally:
                self._pending_full_said(None)
                self._put_back(None)

    def start(self):
        self.running = True
        # Pick up any pending deferred-check marker from a self-update we
        # were in the middle of when the process restarted. Triggers a
        # one-shot check in the background so the regular scheduler loop
        # starts unblocked. Belt-and-suspenders: even though the method
        # itself is wrapped in try/except, an unexpected failure here must
        # not block the main scheduler thread from starting.
        try:
            self._resume_deferred_check()
        except Exception as e:
            print(f"Deferred-check resume failed (non-fatal): {e}")
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _resume_deferred_check(self):
        """If a deferred-check marker exists and is fresh, run check_all
        immediately on a background thread. The marker is removed once
        `selfupdate.wait_while_watching` returns, before the pass runs,
        so a failed run doesn't loop forever; a stale or unreadable one
        at once. That wait ends when no helper watches this version any
        more, but also at its cap (HEALTH_WAIT_MAX + 120 s) or when the
        question fails — a helper still watching then may roll back
        later, and the version it goes back to finds no marker. A
        process that ends inside the wait leaves the marker; the next
        start does not take it for a self-update restart by that alone
        (`main`, delta audit over F12).

        ALSO claims the current minute via `self._resumed_minute` so the
        main scheduler loop in _run() skips its cron-tick for the same
        minute. Without this, after a self-update restart the deferred
        check AND the regular cron tick would both fire for e.g. 18:00
        and the user gets "Updates Available" twice (one minute apart
        in Telegram because of timing offsets). Reported by the user
        from a real-world v1.17.0 deployment.

        That covers the one minute. For every later one the pass takes
        the scheduler's guard (`_OnePass`) once its wait is over, right
        before its opening line: a cron minute that comes while it walks
        is skipped, and if a cron pass is at work when the wait ends,
        this pass is dropped. In maintenance mode it does not run
        either. The marker is gone in each of these cases. Where the
        start line was left to this pass (`restart_unannounced`), a pass
        that does not run still says that one.

        Wrapped in a broad try/except — a malformed marker must never
        prevent the bot from starting up. Worst case the user waits for
        the next cron tick."""
        path = self.config.deferred_check_file
        if not os.path.exists(path):
            return
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            ts = datetime.fromisoformat(data.get("trigger_time", ""))
            # Strip tz so we can subtract — datetime.now() is naive.
            if ts.tzinfo is not None:
                ts = ts.replace(tzinfo=None)
            age = datetime.now() - ts
            if age > _DEFERRED_CHECK_TTL:
                print(f"Deferred check marker is stale ({age}), discarding")
                os.remove(path)
                return
            print(f"Resuming deferred check after self-update (marker age: {age})")
        except Exception as e:
            print(f"Deferred-check marker unreadable, ignoring: {e}")
            try:
                os.remove(path)
            except OSError:
                pass
            return

        # Claim the current minute so the main loop doesn't double-fire.
        # The deferred check IS this minute's cron tick — just resumed
        # across a process boundary.
        self._resumed_minute = datetime.now().strftime("%Y-%m-%d %H:%M")

        def _run_deferred():
            # Tiny delay so the bot listener / Web UI are fully up before
            # we send the "now checking your containers" message.
            time.sleep(3)
            # Whether this pass holds the guard against a second pass
            # (`_OnePass`); let go on every way out, below.
            mine = False
            try:
                # Then not while the helper still watches this version:
                # with AUTO_SELFUPDATE this pass started inside its watch,
                # and a rollback killed it mid-recreate (pre-tag audit of
                # 3.0, P02). Each update waits again on its own
                # (`update_container`).
                import selfupdate
                selfupdate.wait_while_watching(self.config)
                # The marker goes only now. Removed before the wait, a
                # helper that rolled this version back during it left the
                # version it went back to without the pass (delta audit
                # of 3.0): that start finds the marker and runs it — as
                # long as the rollback came within the wait.
                try:
                    os.remove(path)
                except OSError:
                    pass
                # Nothing autonomous in maintenance mode, and that holds
                # for this pass as for the cron minute's. Asked after the
                # wait, so it is the answer of the moment the pass would
                # start, and before the opening line: a pass that does
                # not run says nothing. Before beta.4 nobody asked here,
                # and the pass checked every host and handed their
                # updates on (measured).
                from maintenance import is_active as _in_maintenance
                walk = True
                if _in_maintenance(self.config):
                    print("Deferred check skipped — maintenance mode active")
                    walk = False
                # One pass at a time. Taken only now: a cron minute that
                # matched during the wait above ran as it always did. If
                # that pass is still at it, it does this one's work — the
                # same hosts, the same check — and this one is dropped.
                if walk:
                    now = self._clock()
                    held = self._pass.take("the deferred check", now)
                    if held is not None:
                        print("Deferred check dropped — "
                              + _still_running(held, now))
                        walk = False
                    else:
                        mine = True
                # A pass that does not walk has no "checking your
                # containers" to say. But the line that does say the
                # restart happened is this one: `main` leaves its start
                # line out on such a start (`restart_unannounced`), so
                # without it nobody would hear the new version is up.
                # Then the plain start line, which claims no check.
                if not walk and not getattr(self, "restart_unannounced",
                                            False):
                    return
                from version import VERSION
                resumed_msg = self.bot.t(
                    "selfupdate_resumed_check" if walk else "startup_message",
                    version=VERSION)
                # Routine, so the seam's `announce`: quiet hours apply,
                # on every channel alike.
                # The seam fans out by itself — Telegram and every
                # plugin, once each. A second `notifier.send_message`
                # stood here after the conversion and every plugin
                # channel got this twice, which is exactly #61.
                seam = getattr(self.bot, "broadcast", None)
                if seam is not None:
                    seam.announce(resumed_msg)
                else:
                    if self.bot.enabled:
                        self.bot.send_message(resumed_msg, auto=True)
                    notifier = getattr(self.bot, "notifier", None)
                    if notifier and notifier.has_channels():
                        notifier.send_message(resumed_msg)
                if not walk:
                    return
                # The same row of claims as a scheduled pass, so the
                # same hold on the drainer (see `_hold_queue`).
                engine = getattr(self, "engine", None)
                if engine is not None:
                    engine.hold_drain()
                # One status message over the hosts (UX6).
                auto_pass = self._auto_pass_begin()
                try:
                    # Straight `check_all`, not `_check_host`: this pass
                    # never read or wrote the memory of dead hosts.
                    self._walk_hosts(lambda c, _name: c.check_all(),
                                     what="Deferred check", scheduled=False)
                finally:
                    self._auto_pass_end(auto_pass)
                    if engine is not None:
                        engine.let_drain_go()
            except Exception as e:
                print(f"Deferred check error: {e}")
            finally:
                if mine:
                    self._pass.let_go()

        threading.Thread(target=_run_deferred, daemon=True).start()

    def stop(self):
        self.running = False
        # A pass that is still running is not waited for. Its worker is
        # a daemon thread, as the loop's is, and ends with the process:
        # what a stop cuts is what it cut while the pass ran on the loop.
        # Messages still on their way get a moment, not the whole stop:
        # a channel that is down would otherwise hold the shutdown.
        box = getattr(self, "_outbox", None)
        if box is not None:
            box.drain(self.STOP_GRACE)

    def _matches_cron(self, now):
        """Simple cron matching: minute hour day month weekday.

        A schedule that raises here is one the checks let through: a
        step of 0 did, until `validate_cron` turned it away, and the
        uncaught ZeroDivisionError ended this thread — no checks, no
        monitor, no disk check, no heartbeat after it (measured). Now it
        counts as a schedule that can't be used: no pass runs, the rest
        of the round goes on, and the log says it once per schedule.
        """
        expr = self.config.cron_schedule
        try:
            return cron_matches(expr, now)
        except Exception as e:
            if getattr(self, "_cron_unusable", None) != expr:
                self._cron_unusable = expr
                print(f"Schedule {expr!r} can't be read "
                      f"({type(e).__name__}: {e}) — no scheduled check "
                      f"runs until it is changed.", flush=True)
            return False

    def _run(self):
        # Pre-claim the resumed minute if we just came back from a
        # self-update. Prevents the cron tick from firing a second time
        # for the same minute the deferred-check is already handling.
        last_check = getattr(self, "_resumed_minute", None)
        last_weekly = None
        # Monotonic timestamps of the last disk check and monitor pass;
        # None means "never", so both run on the loop's first pass.
        # `time.monotonic()` counts from system boot on Linux, and the
        # 0.0 these started at read as "ran at boot": measured with an
        # injected clock, a host up 5 s got its first disk check 300 s
        # later and, at a 600 s monitor interval, its first monitor pass
        # 600 s later. On a host up for days 0.0 happened to work.
        last_disk_ts = None
        last_mon_ts = None
        # Container state monitor (#2, @NotRetarded) — same own-cadence
        # pattern as the disk check. Constructed lazily so a disabled
        # monitor costs nothing.
        # One monitor per host, each with its own baseline and its own event
        # stream. Update checking has been multi-host since v1.62.0, but the
        # crash and health monitor was only ever built for the local box —
        # measured on a live two-host install: a Podman container died with
        # exit 42 and nothing was reported, while the same instance
        # cheerfully logged "Managing 2 hosts". A shared monitor would not
        # do: the baseline diff is per-host state, and one host's sweep
        # would read the other's containers as vanished.
        monitors = []
        # Built in the loop, not before it: a host list that throws at the
        # start must not end the thread, and the monitors are built in a
        # later round, once it answers.
        monitors_built = not getattr(self.config, "monitor_enabled", True)

        def build_monitors():
            from monitor import ContainerMonitor
            return [ContainerMonitor(
                self.config, checker, self.bot,
                backend=getattr(checker, "backend", None),
                host_name=host_name, post=self._post,
                host=self._host_named(host_name),
                keep_baseline=self._cron_pass_running)
                for checker, host_name in self._checkers()]

        print(f"Scheduler started with schedule: {self.config.cron_schedule}")
        if last_check:
            print(f"Initial cron tick for {last_check} claimed by deferred-check (post-selfupdate)")

        # The cron minute's pass runs on a worker thread (`_tick`), and the
        # hold on the queue it takes (`_hold_queue`) is the worker's: taken
        # and let go there, on every way out of the pass. The loop holds
        # nothing, so nothing is left to let go when it ends. Before
        # beta.4 the pass ran right here, and for as long as it took —
        # a held update, a channel that hung on every send — the loop
        # did nothing else: no disk check, no monitor pass, no heartbeat.
        while self.running:
            # A pass that applied a self-update says so here
            # (`_run_pass`), and the loop ends as it did when the pass
            # ran on this thread: the helper is about to stop the
            # process, and nothing else is started in its last seconds.
            if getattr(self, "_restarting", False):
                return
            # The outside monitor's ping, when one is set: first, so
            # a round that ends early (maintenance) still counts.
            self._beat()
            now = datetime.now()
            current_minute = now.strftime("%Y-%m-%d %H:%M")

            # Weekly report: independent of the cron schedule. Fires at the
            # configured weekday + hour, at most once per day.
            current_hour = now.strftime("%Y-%m-%d %H")
            if current_hour != last_weekly:
                last_weekly = current_hour
                try:
                    from weekly_report import maybe_send_weekly_report
                    from i18n import get_translator
                    today = now.date().isoformat()
                    # In-memory guard: if the state file couldn't be written
                    # last time (e.g. full disk), should_send_now would re-fire
                    # the report every hour. Skip if we already sent it today.
                    if self._weekly_sent_date != today:
                        t = get_translator(self.config.language)
                        self._post(self._weekly_report,
                                   maybe_send_weekly_report, t, today)
                except Exception as e:
                    print(f"Weekly report check error: {e}")

            if current_minute != last_check and self._matches_cron(now):
                last_check = current_minute
                try:
                    ran = self._tick(current_minute)
                except Exception as e:                  # noqa: BLE001
                    # Whatever throws before the pass is on its worker
                    # (the maintenance check, the thread's start) ends
                    # this minute's pass, not the loop: the next cron
                    # minute runs again. What throws inside the pass
                    # is caught on the worker, in the same words
                    # (`_run_pass`).
                    print(f"Scheduled check at {current_minute} "
                          f"failed: {e}", flush=True)
                    ran = None
                if ran == TICK_STARTED:
                    for mon in monitors:
                        getattr(mon, "pass_started", lambda: None)()
                if ran == TICK_MAINTENANCE:
                    # The rest of the round is skipped with it: disk
                    # check, monitor and `_after_tick`.
                    time.sleep(30)
                    continue

            # Disk monitoring on its OWN cadence — decoupled from the update
            # cron. A disk can fill in minutes; tying the check to a once-a-day
            # cron meant a crash-looping container filled the disk between two
            # daily ticks with no warning at all (2026-06-18). Runs every
            # disk_check_interval_seconds (default 300). Skipped in maintenance.
            # Not after an applied self-update, which the pass can report
            # at any moment of the round: a disk warning said in those
            # last seconds counts as said for 23 hours, and its cleanup
            # is refused beside the swap.
            if getattr(self, "_restarting", False):
                return
            try:
                from maintenance import is_active as _maint_active
                disk_interval = int(getattr(self.config, "disk_check_interval_seconds", 300) or 300)
                if ((last_disk_ts is None
                        or time.monotonic() - last_disk_ts >= disk_interval)
                        and not _maint_active(self.config)):
                    last_disk_ts = time.monotonic()
                    self._check_disk_space()
            except Exception as e:
                print(f"Disk space check error: {e}")

            # Container state monitor — transitions only, quiet during
            # updates (the tick itself checks the update mutex) and in
            # maintenance mode. Asked a second time for the pass that
            # applied a self-update during the disk check.
            if getattr(self, "_restarting", False):
                return
            if not monitors_built:
                try:
                    monitors = build_monitors()
                    monitors_built = True
                except Exception as e:                  # noqa: BLE001
                    print(f"Monitors not started yet: {e}", flush=True)
            try:
                if monitors:
                    from maintenance import is_active as _maint_active2
                    mon_interval = int(getattr(self.config, "monitor_interval_seconds", 60) or 60)
                    if _maint_active2(self.config):
                        # Nobody looks: the unhealthy wait starts again.
                        for mon in monitors:
                            getattr(mon, "restart_health_wait",
                                    lambda: None)()
                    if ((last_mon_ts is None
                            or time.monotonic() - last_mon_ts >= mon_interval)
                            and not _maint_active2(self.config)):
                        last_mon_ts = time.monotonic()
                        for mon in monitors:
                            try:
                                mon.tick()
                            except Exception as e:
                                # One unreachable host must not silence the
                                # others — that would turn a network blip on
                                # the NAS into a blind spot at home.
                                print(f"Monitor error ({mon.host_name or 'local'}): {e}")
            except Exception as e:
                print(f"Monitor error: {e}")

            # Asked again: the pass runs beside this round, and one
            # that applied a self-update meanwhile ends the loop
            # without `_after_tick`, as it always did.
            if getattr(self, "_restarting", False):
                return
            self._after_tick()

            time.sleep(30)

    def _beat(self):
        """This round's heartbeat: follow the configuration, and ping
        unless a pass has been running for more than `PASS_OVERDUE`."""
        import heartbeat
        beat = getattr(self, "_heartbeat", None)
        setting = heartbeat.setting(self.config)
        if setting != getattr(self, "_heartbeat_from", None):
            self._heartbeat_from = setting
            beat = self._heartbeat = heartbeat.follow(beat, self.config)
        if beat is None:
            self._heartbeat_held = False
            return
        held = self._pass.running()
        if held is not None and self._clock() - held[1] > PASS_OVERDUE:
            if not getattr(self, "_heartbeat_held", False):
                self._heartbeat_held = True
                print(f"Heartbeat: {held[0]} has been running for more "
                      f"than 2 hours — no pings until it ends", flush=True)
            return
        if getattr(self, "_heartbeat_held", False):
            self._heartbeat_held = False
            print("Heartbeat: that pass is over, pinging again", flush=True)
        beat.beat()

    def _tick(self, minute):
        """The cron minute `minute` (as `_run` keeps it, "YYYY-MM-DD
        HH:MM"), on the loop's thread: it starts the scheduled pass on a
        worker thread (`_run_pass`) and comes back. Returns TICK_STARTED,
        TICK_MAINTENANCE, TICK_SKIPPED or TICK_RESTARTING for `_run`,
        which keeps the
        loop's own state (the minute already done, the disk and monitor
        clocks, the monitors) and decides what the round does next.

        TICK_SKIPPED: another pass was running (`_OnePass`), and this
        minute did nothing. `_run` has the minute down as done, so it is
        logged once and not tried again.

        TICK_STARTED: the pass has the guard and its hold on the queue,
        and runs beside the loop from here. The round goes on with the
        disk check, the monitors and `_after_tick`, and so does every
        round after it, however long the pass takes.

        TICK_RESTARTING: the pass before this one applied a self-update.
        No pass is started, and `_run` ends the next time it looks.
        """
        # Maintenance-mode short-circuit: skip the entire tick.
        # Disk-warning, weekly-report etc. all get skipped too —
        # the whole point of maintenance is "nothing autonomous".
        from maintenance import is_active as _maint_active
        if _maint_active(self.config):
            print(f"Scheduled check at {minute} skipped — maintenance mode active")
            return TICK_MAINTENANCE
        # One pass at a time (`_OnePass`). The check resumed after a
        # self-update can still be walking the hosts when this minute
        # comes; then this minute is skipped, whole: no hold on the
        # queue, no self-update check, nothing kept for later. The pass
        # that runs is doing the same work.
        now = self._clock()
        held = self._pass.take(f"the scheduled check of {minute}", now)
        if held is not None:
            print(f"Scheduled check at {minute} skipped — "
                  + _still_running(held, now))
            return TICK_SKIPPED
        # A pass that applied a self-update says so before it lets the
        # guard go (`_run_pass`). So whoever gets the guard knows here
        # whether that happened, and starts no pass after it. The loop
        # reads `_restarting` itself and ends before this round is over.
        if getattr(self, "_restarting", False):
            self._pass.let_go()
            return TICK_RESTARTING
        # The guard is the pass's from here. Its worker lets it go on
        # every way out (`_run_pass`); a worker that could not be started
        # never will, so that case lets go here.
        try:
            holds = threading.Event()
            worker = threading.Thread(
                target=self._run_pass, args=(minute, holds),
                name="scheduled pass", daemon=True)
            self._worker = worker
            worker.start()
        except BaseException:
            self._pass.let_go()
            raise
        # The round goes on only once the pass holds the queue
        # (`_hold_queue`, the first thing the worker does). What this
        # round can claim beside a pass — the disk warning's cleanup, the
        # sweep in `_after_tick` — is kept back by that hold and by
        # nothing else. Measured with the worker's first step held up:
        # without this wait the disk warning's cleanup pruned at once,
        # beside a pass that was about to claim.
        # Bounded, like every wait of the loop: a worker that has not got
        # there after PASS_HOLD_WAIT does not keep the round any longer.
        holds.wait(self.PASS_HOLD_WAIT)
        return TICK_STARTED

    def _run_pass(self, minute, holds=None):
        """The scheduled pass of one cron minute, on its worker thread:
        the self-update first, then every host's check and auto-updates,
        then the cleanup after them. `_tick` took the guard for it
        (`_OnePass`); it is let go here, with the hold on the queue, on
        every way out. `holds` is set once the hold is taken, which is
        what `_tick` waits for.

        Returns TICK_RAN, or TICK_RESTARTING after an applied
        self-update; then `_restarting` is set as well, which is what
        the loop reads. Whatever raises in here ends this pass and is
        logged with its minute; the next cron minute runs again.

        The pass's messages are sent from this thread, as they were
        from the loop's: a channel that hangs slows the pass by its
        timeouts, one message after the other, and no longer the loop.
        """
        try:
            print(f"Scheduled check triggered at {minute}")
            # From here to its end the pass claims and releases the
            # lock several times, and a queued update must not take it
            # in between (see `_hold_queue`).
            self._hold_queue()
            if holds is not None:
                holds.set()

            # Auto self-update FIRST. If a new image is available we
            # restart this process before running the container-update
            # check — that way the check itself runs on the new code
            # and the user gets one linear notification story rather
            # than "5 updates found" → bot dies mid-conversation →
            # silent restart. The deferred-check marker (handled in
            # _resume_deferred_check on next boot) carries the intent
            # across the restart.
            if self.config.auto_selfupdate:
                try:
                    applied = self.bot.check_selfupdate_auto(defer_check=True)
                    if applied:
                        # Helper container is about to stop us.
                        # check_selfupdate_auto already wrote the
                        # deferred-check marker, so the freshly-booted
                        # process will run check_all() in our place.
                        print("Self-update applied, exiting tick — check will resume after restart")
                        # Said before the guard goes, so `_tick` never
                        # starts another pass after this one.
                        self._restarting = True
                        return TICK_RESTARTING
                except Exception as e:
                    print(f"Auto selfupdate error: {e}")

            # One status message in Telegram over every host
            # (UX6); closed below, after the last host.
            # The status is closed whatever leaves the walk, the way the
            # resumed pass closes it (`_resume_deferred_check`).
            auto_pass = self._auto_pass_begin()
            try:
                auto_updated = self._walk_hosts(self._check_host,
                                                what="Scheduled check",
                                                scheduled=True)
            finally:
                self._auto_pass_end(auto_pass)

            # Auto cleanup after successful auto-updates. The grace-hours
            # filter (default 24h) in cleanup_images() prevents removing
            # images we just pulled — the rollback safety-net stays
            # intact. With cleanup_backup_local_only enabled, locally-
            # built images are saved as tarballs first.
            if self.config.auto_cleanup and auto_updated > 0:
                try:
                    self._auto_cleanup()
                except Exception as e:
                    print(f"Auto cleanup error: {e}")
            return TICK_RAN
        except Exception as e:                              # noqa: BLE001
            # What the loop caught while the pass ran on its thread
            # (the queue hold, the host list): this pass is over, the
            # scheduler is not.
            print(f"Scheduled check at {minute} failed: {e}", flush=True)
            return TICK_RAN
        finally:
            # Every way out: the pass ran, a self-update was applied,
            # or something raised. The hold first and the guard last:
            # while the guard is held no second pass exists, so
            # `_queue_held` is this pass's alone.
            try:
                self._let_queue_go()
            finally:
                self._pass.let_go()

    def _cron_pass_running(self):
        """Whether the cron minute's pass is running right now. What the
        monitors ask while an update holds their host
        (`ContainerMonitor.tick`): during this pass they keep their
        baseline, so what died while the pass updated is reported once
        the host is free again, as it was after the pass while the loop
        ran it. Not the check resumed after a self-update: that one
        always ran beside the loop, and its updates drop the baseline as
        before."""
        worker = getattr(self, "_worker", None)
        return worker is not None and worker.is_alive()

    def _auto_pass_begin(self):
        """Start one Telegram status message for a pass over several
        hosts (UX6), or None: one host, or a bot without passes.

        `handle_autoupdates` runs once per host, and each run opened a
        status message and closed it with a line that notifies — nine
        containers on two hosts were four notifications, two of them
        closing lines. My decision after the live test of 22.11.2026:
        one status message, two notifications for nine containers on two
        hosts; its lines grouped by host. A pass over one host stays as
        it was. Never raises."""
        begin = getattr(self.bot, "auto_pass_begin", None)
        try:
            if callable(begin) and len(self._checkers()) > 1:
                return begin()
        except Exception as e:                              # noqa: BLE001
            print(f"Auto-update status could not be opened: {e}")
        return None

    def _auto_pass_end(self, auto_pass):
        """Close what `_auto_pass_begin` opened. Never raises."""
        if auto_pass is None:
            return
        try:
            self.bot.auto_pass_end(auto_pass)
        except Exception as e:                              # noqa: BLE001
            print(f"Auto-update status could not be closed: {e}")

    def _after_tick(self):
        """The end of a round of `_run`, right before its sleep.

        Work that must not depend on a front end hangs off here, and it
        inherits two ways out of a round that skip this. In maintenance
        mode every round that lands in a cron minute sleeps and goes on
        early, and that is every round of the minute, not only the
        first: a round that starts at :30 or later has its next one in a
        new minute too. With a cron of every minute the gap between two
        runs of this is 30 s or 60 s, depending on where in the minute
        the loop started. After a pass applied a self-update the loop
        ends the next time it looks, without this. Both are pinned in
        scripts/test_scheduler_after_tick.py. A queued update therefore
        waits up to 60 s here on an install whose only sweep this is;
        the release that ends the update it queued behind kicks the
        drain sooner, wherever that release is — except inside a
        scheduled pass, which holds the drainer back until its own end
        (`_hold_queue`), so that it does not take the lock between two
        hosts. That hold is the pass's, taken and let go on its worker:
        this runs beside a pass every 30 s and must leave it alone, so
        the sweep here only leaves a kick that the hold keeps.
        """
        # Anything a dead network swallowed is still waiting. This loop
        # is the only thing that runs on its own no matter what else is
        # configured, so it is where a held notification gets its next
        # go — within 30s of the network coming back (#66,
        # @NotRetarded, whose crash alert went out over Discord and
        # never over Telegram). On the outbox, not here: a resend to a
        # channel that is still down takes a plugin's full three tries,
        # up to 51 s, and the queue skips that channel only for the rest
        # of the same retry. One retry waits at a time; the next pass
        # asks again.
        self._post(self._flush_held, key="flush")
        # Queued updates nobody has worked off yet (Q13). Every release
        # of the lock kicks the engine's drainer already; this is for
        # what a release does not cover, and on an install without
        # Telegram it is the only sweep there is. Never blocks: the drain
        # runs on its own thread, and the sweep itself never raises.
        engine = getattr(self, "engine", None)
        if engine is not None:
            try:
                engine.sweep_queue(engine.kick_drain)
            except Exception as e:                      # noqa: BLE001
                print(f"Queue sweep error: {e}")

    def _flush_held(self):
        """The retry of held notifications (#66), on the outbox."""
        try:
            import notify_retry
            notify_retry.flush()
        except Exception as e:
            print(f"Notify retry error: {e}")

    def _weekly_report(self, send, t, today):
        """The weekly report, on the outbox. `today` is remembered once it
        went out, so a state file that cannot be written does not fire
        it again an hour later."""
        try:
            if send(self.config, self.bot, t):
                self._weekly_sent_date = today
        except Exception as e:
            print(f"Weekly report check error: {e}")

    def _host_named(self, host_name):
        """The managed host behind a `_checkers()` name, or None (the
        single-host install, a registry that cannot say)."""
        get = getattr(self.hosts, "get", None) if self.hosts else None
        if not host_name or get is None:
            return None
        try:
            return get(host_name)
        except Exception:                                   # noqa: BLE001
            return None

    def _check_host(self, checker, host_name):
        """`check_all` on one host of the scheduled pass, writing the
        memory of hosts that just failed (S8) but not reading it (F1).

        Every host is asked, also one still in its cooldown: this answer
        decides the host's auto-updates until the next cron match, and a
        single failed read a minute earlier — by the monitor, a chat or
        the Web — kept a host that answers again out of the night's pass
        and reported it as down (A86, A78, measured on 0af5304). That
        revises S8's decision for this pass; the monitor and the chats'
        reads still skip a host in its cooldown. A host that could not
        list its containers is remembered for the others, and
        `_host_failed` reports it once per outage; one that answered is
        forgotten. The same walk the chats' reads use
        (`container_flags.check_on_hosts`). A single-host install raises
        as before."""
        import container_flags
        host = self._host_named(host_name)
        walk = container_flags.check_on_hosts(
            [host] if host is not None else None,
            checker_for=lambda _h: checker, use_cache=True, ask_dead=True,
            t=getattr(self.bot, "t", None))
        if walk and walk[0].error is not None:
            raise walk[0].error
        return walk[0].updates if walk else None

    def _hold_queue(self):
        """Keep the drainer back for the rest of this pass.

        A scheduled pass claims and releases the update lock once per
        step — the self-update check, each host's `handle_autoupdates`,
        the post-update cleanup — and every release kicks the drainer.
        Measured on the first Q13 tree: a key
        queued during the first host's batch was drained in the gap, the
        second host's batch printed "Auto-update skipped" and waited for
        the next cron match, and with the key queued during the last
        host's batch both cleanups said they skipped. Kicks that land
        while this holds are kept, and the end of the pass lets them go
        (`_run_pass`, on every way out: the pass ran, a self-update was
        applied, something raised). Scheduled passes only; outside one a
        release kicks at once, as before.

        Called on the pass's worker thread, and that matters: the engine
        keeps which thread holds, and only that thread's cleanup counts
        as the pass's own (`_cleanup_must_wait`). The disk warning's
        cleanup comes from the loop, which goes on beside the pass since
        beta.4; while this holds it is answered "busy" and goes to the
        cleanup queue, which runs it after the pass.
        """
        engine = getattr(self, "engine", None)
        if engine is None or getattr(self, "_queue_held", False):
            return
        engine.hold_drain()
        self._queue_held = True

    def _let_queue_go(self):
        """End `_hold_queue`, if this pass holds. Never raises."""
        engine = getattr(self, "engine", None)
        if engine is None or not getattr(self, "_queue_held", False):
            return
        self._queue_held = False
        engine.let_drain_go()

    def _auto_cleanup(self):
        """The cleanup after automatic updates (AUTO_CLEANUP).

        Guarded like every cleanup. Met by another update flow (a manual
        batch in the bot thread, a queued tap) it used to be skipped — the
        next trigger cleaned instead, which after a nightly pass meant the
        next night. Since C1 it waits behind that flow in the engine's
        cleanup queue, gate and all, and reports here when it ran.
        """
        ok, msg = self.bot.cleanup_guarded(self.checker)
        if ok is not None:
            self._post(self._report_auto_cleanup, ok, msg)
            return
        engine = getattr(self.bot, "engine", None)
        queued = None
        if engine is not None and hasattr(engine, "queue_cleanup"):
            queued = engine.queue_cleanup(
                [None], checker_for=lambda h: self.checker,
                deliver=self._deliver_auto_cleanup, channel="auto")
        if queued is None:
            print(f"Auto cleanup skipped: {msg}")
        else:
            print("Auto cleanup queued: it runs once the updates are done "
                  "and every container runs cleanly")

    def _deliver_auto_cleanup(self, outcome):
        """What the queued automatic cleanup came to (C1).

        Told like a cleanup that ran: what it freed, and also what the
        queue says instead of running — a failed gate with the
        containers that are not clean, a host left out, the entry
        dropped. My decision of 28.11. names the scheduled cleanup among
        the paths that get that message. A prune that itself failed
        stays in the log, as in 2.x: a text that is not ok, and a
        `cleanup_error` — the prune raising on a host, or the gate's
        own walk raising. 2.x printed a prune that raised as "Auto
        cleanup error", to the log only.
        """
        for r in outcome.replies:
            text = r.text or self.bot.t(r.key, **(r.params or {}))
            self._report_auto_cleanup(_told_ok(r), text)

    def _report_auto_cleanup(self, ok, msg):
        print(f"Auto cleanup: {msg}")
        # Not the seam, on purpose: the plugins get
        # `cleanup_auto_prefix` and Telegram the bare
        # text, and the seam carries one text to
        # everybody. The prefix is what tells a
        # webhook reader this was the automatic run.
        notifier = getattr(self.bot, "notifier", None)
        if ok and notifier and notifier.has_channels():
            notifier.send_message(self.bot.t("cleanup_auto_prefix", message=msg))
        if ok and self.bot.enabled:
            # No 🧹 in front: `cleanup_images` already
            # opens with ✅ or ❌, and two status icons
            # back to back read as a rendering fault.
            self.bot.send_message(msg, auto=True)

    def _check_disk_space(self):
        action, percent, free_gb = self.checker.check_disk_usage()
        if action == "ok":
            self._disk_warned_at = None  # back below threshold — re-arm
            return
        if action == "silent":
            return  # already warned today (persisted throttle)
        # action == "warn". The file-based throttle in check_disk_usage can't
        # persist its state when the disk is full — exactly the situation here —
        # so it would return "warn" on every pass. The in-memory guard keeps
        # the notification to ~once/day even when the state file can't be written.
        now_ts = time.time()
        if self._disk_warned_at and now_ts - self._disk_warned_at < 23 * 3600:
            return
        self._disk_warned_at = now_ts
        # Extended warning body (#2, @famewolf): a bare "disk at X%" gets lost
        # in the noise. Tell the user how much can be reclaimed with
        # `/cleanup` and whether auto-cleanup would have already done it —
        # then the warning is actionable, not just informational.
        reclaim = self.checker.reclaimable_bytes()
        msg = self._disk_warning_text(self.bot.t, percent, free_gb, reclaim)
        self._post(self._announce_disk_warning, msg)
        # The log stays English, whatever the install speaks.
        print(self._disk_warning_text(get_translator("en"), percent, free_gb,
                                      reclaim))

        if self.config.disk_warn_auto_cleanup:
            print("Disk warning + auto-cleanup enabled — running cleanup")
            # Guarded: if an update is mid-flight, pruning now could delete
            # the image it just pulled. It used to skip, on the reading
            # that the disk monitor re-fires within minutes. It does not:
            # this warning, and the cleanup behind it, are held back for
            # 23 hours (`_disk_warned_at` above, the state file in
            # `check_disk_usage`). So since C1 it waits in the cleanup
            # queue like the others, gate and all.
            ok, cmsg = self.bot.cleanup_guarded(self.checker)
            if ok is None:
                self._queue_disk_cleanup(cmsg)
                return
            self._post(self._announce_disk_cleanup, cmsg)

    def _disk_warning_text(self, t, percent, free_gb, reclaim):
        """The disk warning in the language of `t`."""
        lines = [t("disk_warn_usage", percent=percent,
                   free=_disk_size(free_gb * 1024 ** 3, always_gb=True))]
        if reclaim > 0:
            lines.append(t("disk_warn_reclaimable", size=_disk_size(reclaim)))
        if not self.config.disk_warn_auto_cleanup:
            lines.append(t("disk_warn_auto_off"))
        return "\n".join(lines)

    def _announce_disk_warning(self, msg):
        """The disk warning, on both legs (on the outbox)."""
        # One text, both legs, routine on each — `announce`. It was a
        # hand-written pair, and those are where a second half goes
        # missing when somebody adds a line.
        seam = getattr(self.bot, "broadcast", None)
        if seam is not None:
            seam.announce(msg)
        else:
            notifier = getattr(self.bot, "notifier", None)
            if notifier and notifier.has_channels():
                notifier.send_message(msg)
            if self.bot.enabled:
                self.bot.send_message(msg, auto=True)

    def _announce_disk_cleanup(self, cmsg):
        """What the disk-warning cleanup came to, on both legs."""
        full = self.bot.t("cleanup_disk_prefix", message=cmsg)
        # Same text on both legs again, so the seam — a hand-written
        # pair is where a second half goes missing.
        seam = getattr(self.bot, "broadcast", None)
        if seam is not None:
            seam.announce(full)
        else:
            notifier = getattr(self.bot, "notifier", None)
            if notifier and notifier.has_channels():
                notifier.send_message(full)
            if self.bot.enabled:
                self.bot.send_message(full, auto=True)

    def _queue_disk_cleanup(self, msg):
        """The disk-warning cleanup met by an update: queued, or skipped
        when nothing may be queued (a stop, a swap)."""
        engine = getattr(self.bot, "engine", None)
        queued = None
        if engine is not None and hasattr(engine, "queue_cleanup"):
            queued = engine.queue_cleanup(
                [None], checker_for=lambda h: self.checker,
                deliver=self._deliver_disk_cleanup, channel="disk")
        if queued is None:
            print(f"Disk auto cleanup skipped: {msg}")
        else:
            print("Disk auto cleanup queued: it runs once the updates are "
                  "done and every container runs cleanly")

    def _deliver_disk_cleanup(self, outcome):
        """What the queued disk-warning cleanup came to (C1 Nachtrag).

        Announced like the one that ran at once — which announces its
        text whether it worked or not — and so is what the queue says
        instead of pruning. A `cleanup_error` stays in the log: in 2.x
        a prune that raised here went to the scheduler's log and nowhere
        else.
        """
        for r in outcome.replies:
            text = r.text or self.bot.t(r.key, **(r.params or {}))
            if not r.text and r.key == "cleanup_error":
                print(f"Disk auto cleanup error: {text}")
                continue
            self._announce_disk_cleanup(text)
