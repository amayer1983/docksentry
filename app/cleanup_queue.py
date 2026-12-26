"""A cleanup asked for while updates run waits for them (C1).

Until C1 a cleanup that met an update answered `cleanup_busy` — "try
again once they finish" — and did nothing. That was safe and useless in
equal measure: `/cleanup` is what you type after a round of updates,
and a round of updates is exactly when it said no. My decision of
28.11.2026 (Andreas: "Cleanup gerne in die Schlange, aber erst wenn die
Container alle sauber laufen und sicher auf healthy stehen"):

* It goes in the queue, as an entry of its own, and the answer says so
  (`cleanup_queued`). A second wish while one waits joins it: one prune
  per host, and every asker hears about the hosts it asked for — a
  channel that asked twice once.
* It is its turn when no host updates, nothing is queued before it, no
  scheduled pass is under way (it holds the drainer between two hosts'
  batches, `hold_drain`) and no self-update waits. Then the gate: every container that ran before
  the updates runs again — stable, i.e. no restart inside the window an
  update itself watches for (`UpdateChecker.CRASHLOOP_STABLE_SECONDS`),
  and with a healthcheck `healthy` through that window. Only then does it
  prune,
  holding every host, as before (P1).
* Not green within the gate's time, and no cleanup runs: the message
  names what is not clean, with its host — or the host whose state could
  not be read — and the rollback images stay.
* An update asked for while it waits goes first. The gate then ends, and
  the next release starts it again from the beginning — also when that
  update came and went while the gate was looking or between two of its
  looks: the lock's claim count tells. A scheduled pass that begins
  during the gate's last look holds it back too, and there it is the
  end of the pass's hold that starts it again (`let_drain_go`, or the
  next sweep in the scheduler's `_after_tick`), not a release: the
  gate's own last kick finds the hold still there.
* A stop or a self-update while it waits: it does not run, and the asker
  is told — the queue lives in memory and goes with the process.

The gate's time is ten minutes, or `HEALTHCHECK_MAX_STARTING` when that
is longer: what an update itself gives a container to come up. Measured
on my own machine on 28.11.2026 (`docker inspect`, 22 containers, 13
with a healthcheck): the slowest verdict a healthcheck can reach is
GitLab's, interval 60 s × 5 retries = 300 s until "unhealthy"; the next
are 180 s (interval 60 s × 3) and 150 s (start period 30 s + 10 s × 12).
Ten minutes is twice the slowest. A container still starting after that
is one an update would also have left "starting" and warned about.

Which containers "ran before the updates": the host's `ps` taken when
the cleanup is queued (on a thread of its own, so a slow host does not
hold up the command), plus whatever Docksentry itself stopped, started
or recreated from then on (`touched`) — a container mid-recreate at
that moment is not in `ps`. A host whose list could not be read then is
listed at the gate. A host that does not answer at the gate is left
out of the cleanup and named: it could not be pruned anyway, so its
rollback images are not at stake.

`touched` has two sources. The one that counts is `begin`/`end`
(`touching`), called where the work is done and not by who asked for
it: `UpdateChecker._update_standalone` and `_update_compose` (every
update, whoever calls `update_container`: a tap, Update all, the
scheduled pass, a confirmed major from Telegram or the Web UI),
`recreate_dependent` and `recover_dependent`, the cascade's loop in
`UpdateEngine._restart_group_dependents` (for its plain restart),
`lifecycle._run` (stop, start, restart by hand) and
`recovery.recover_interrupted_update` (what the start of the process
puts back). What is between its `begin` and `end` when a cleanup is
queued counts as touched too. The other is the engine's
`mark_updating`, the mark the Web UI's badge reads: it comes earlier,
before a cooldown wait, and only from the callers that set it. Until
25.12.2026 the mark and a line in the cascade were the only sources,
and a confirmed major, which sets no mark, was unknown to a waiting
cleanup (measured on d3e4f75 with a stand-in daemon: its update
failed, the container was gone, and the cleanup pruned).
`scripts/test_cleanup_queue.py` lists every place in `app/` that sends
a daemon a stop, start, restart, rename, rm, run or compose up, and
fails when one appears that is not on its list.

A job that is meant to end (a backup, a one-shot, `restart: no`) is not
"down": a watched container that exited with 0, whose restart count did
not move (the count, not the start time: a job started a second time
by a scheduler that ends with 0 again is a job that ended) and that
Docksentry did not touch since the cleanup was queued (`touched`: an
update that was over before then is not in it), and
one that is gone and untouched, leave the watch. A touched one stays
down whatever its exit code: a recreated container
that ends at once is an update about to be rolled back, and the rollback
needs the image the prune would take; one stopped by hand with /stop is
not a job that ended either, and holds the gate as it did before the
exemption existed (measured on 4eeb71b) — for a container that ran when
the cleanup was queued. A container that was already stopped then, or
is gone (a /stop on it, an update of one that no longer exists), is
watched from the touch on and holds the gate as well, for the ten
minutes: that is new with the exemption (measured on b5ace3e), because
`begin` asks no daemon and cannot tell it from one that is mid-recreate
and so not in `ps`. It costs a second /cleanup, not an image. Exit code other than 0, a state
other than `exited` (a container that was created and never ran also
prints exit code 0), or a rising restart count keep the gate as before.

The state lives on the engine (`_queued_cleanup`, `_cleanup_thread`,
under `_cleanup_lock`), read with getattr throughout, so an engine
assembled by hand simply has none. Two things are kept in this module
instead (`_IN_FLIGHT`, `_ENGINES`): what Docksentry is at right now,
and the engines a cleanup was queued on. The places that say `begin`
have a host's backend at hand and no engine. The gate's clock and sleep are the
engine's `_gate_clock` / `_gate_sleep` when set — not the engine's
`_sleep`, which tests replace with a no-op: with a real clock and a
sleep that returns at once the gate would spin for ten minutes.
"""

import contextlib
import threading
import time
import weakref

from container_store import LOCAL_HOST, host_key, split_host_key

#: The gate's minimum time; see the module docstring for the measurement.
GATE_SECONDS = 600
#: How often the gate looks — the update's own health poll.
POLL_SECONDS = 10
#: The stability window when the checker does not name one.
STABLE_SECONDS = 30
#: How many containers the "not clean" message names before "+N more".
NAMED_MAX = 10

#: One line per container: name, state, health (empty without a
#: healthcheck), restart count, start time, exit code. Measured on
#: 28.11.2026: Docker prints `/name`, podman 4.9.3 `name`; both print the
#: found ones and exit non-zero for a name that is gone (1 and 125).
#: Measured on 25.12.2026 (docker 29.10.2 in a throwaway dind, podman
#: 4.9.3): the exit code is 0 for a container that ended with 0, 1 for
#: one that ended with 1, 0 for one that is running, and 0 for one that
#: was created and never ran (state `created`): so the code alone does
#: not tell "finished"; the state `exited` does.
INSPECT_FMT = ("{{.Name}}\t{{.State.Status}}\t"
               "{{if .State.Health}}{{.State.Health.Status}}{{end}}\t"
               "{{.RestartCount}}\t{{.State.StartedAt}}\t"
               "{{.State.ExitCode}}")


def _being_stopped():
    try:
        import selfupdate
        return selfupdate.stopping.is_set()
    except Exception:                                       # noqa: BLE001
        return False


def _host_name(host):
    if host is None:
        return LOCAL_HOST
    return getattr(host, "name", None) or LOCAL_HOST


def _lock(engine):
    lock = getattr(engine, "_cleanup_lock", None)
    if lock is None:
        lock = threading.Lock()
        try:
            engine._cleanup_lock = lock
        except Exception:                                   # noqa: BLE001
            pass
    return lock


def gate_seconds(config):
    """Ten minutes, or HEALTHCHECK_MAX_STARTING when that is longer."""
    try:
        mx = int(getattr(config, "healthcheck_max_starting", 0) or 0)
    except (TypeError, ValueError):
        mx = 0
    return max(GATE_SECONDS, mx)


class Entry:
    """The one waiting cleanup."""

    def __init__(self):
        #: host name → the host object the first asker named.
        self.hosts = {}
        #: host name → that asker's `checker_for`.
        self.checker_for = {}
        #: channel → (deliver, {host names it asked for}).
        self.wanted = {}
        #: host name → container names running when it was queued, or
        #: None while that list is not there (yet).
        self.seen = {}
        #: Host keys Docksentry stopped, started or recreated since, or
        #: was at when this was queued (`begin`, `mark_updating`).
        self.touched = set()
        #: The engine's cleanup lock, which `touch` adds under; set by
        #: `queue`. `_look` takes its copy of `touched` under it.
        self.lock = None
        self.snappers = []

    def touched_now(self):
        """A copy of `touched` that no `touch` can change halfway."""
        if self.lock is None:
            return set(self.touched)
        with self.lock:
            return set(self.touched)


def blocked(engine):
    """Whether anything goes before a waiting cleanup: a host held, an
    update queued, a scheduled pass under way, a self-update waiting or
    under way."""
    try:
        if engine._update_lock.locked():
            return True
    except Exception:                                       # noqa: BLE001
        return True
    return _ahead(engine)


def _ahead(engine):
    """`blocked` without the lock test: what goes first even once the
    gate holds the lock itself."""
    try:
        has = getattr(engine, "has_queued_updates", None)
        if has is not None and has():
            return True
        # A scheduled pass holds the drainer (`hold_drain`) because the
        # lock is free between two hosts' batches and the pass is not
        # done. The gate counts that hold like a queued update; measured
        # on e447323 (C1 review 3): without it the gate pruned in that
        # gap and the next host's batch was "Auto-update skipped". The
        # pass's end (`let_drain_go`, `_after_tick`'s sweep) kicks it.
        if getattr(engine, "_drain_holds", 0):
            return True
        if getattr(engine, "_queued_selfupdate", None):
            return True
        if getattr(engine, "_swap_in_flight", False):
            return True
    except Exception:                                       # noqa: BLE001
        return True
    return False


def _claims(engine):
    """How often the update lock was claimed so far, or None for a lock
    that does not count (a plain lock a test built)."""
    return getattr(getattr(engine, "_update_lock", None), "claims", None)


def waiting(engine):
    return getattr(engine, "_queued_cleanup", None) is not None


def queue(engine, hosts, *, checker_for, deliver, channel):
    """Queue a cleanup of `hosts`, or join the one waiting.

    Returns the Reply to answer with, or None when nothing may be queued
    (a stop, a self-update's swap): the caller then answers as before.
    `deliver(Outcome)` hears the result later, from the gate's thread;
    one per `channel` — the same channel asking again replaces its own.
    """
    from container_flags import Reply
    if _being_stopped() or getattr(engine, "_swap_in_flight", False):
        return None
    fresh = []
    # Before the entry exists: a `begin` from here on finds this engine.
    _know(engine)
    with _lock(engine):
        entry = getattr(engine, "_queued_cleanup", None)
        if entry is None:
            entry = Entry()
            entry.lock = _lock(engine)
            engine._queued_cleanup = entry
        names = set()
        for h in hosts:
            n = _host_name(h)
            names.add(n)
            if n not in entry.hosts:
                entry.hosts[n] = h
                entry.checker_for[n] = checker_for
                entry.seen[n] = None
                fresh.append(n)
        old = entry.wanted.get(channel)
        if old is not None:
            names |= old[1]
        entry.wanted[channel] = (deliver, names)
        # What updates right now ran before it, and is not in `ps` while
        # it is being recreated.
        entry.touched.update(getattr(engine, "_updating", None) or ())
        # The same for what sets no mark: a confirmed major, a dependent
        # in the cascade, a restart by hand.
        entry.touched.update(_in_flight())
    if fresh:
        t = threading.Thread(target=_snapshot, args=(entry, fresh),
                             name="cleanup-snapshot", daemon=True)
        entry.snappers.append(t)
        t.start()
    # The last release may have come between the caller's "busy" and
    # this entry: nothing would start the gate then.
    kick(engine)
    return Reply("cleanup_queued", host=None, ok=True,
                 values={"queued": True})


def touch(engine, key):
    """`key` is being stopped, started or recreated while a cleanup waits
    on `engine` (from `begin`, and from the engine's `mark_updating`)."""
    try:
        with _lock(engine):
            entry = getattr(engine, "_queued_cleanup", None)
            if entry is not None:
                entry.touched.add(key)
    except Exception:                                       # noqa: BLE001
        pass


#: The engines a cleanup was queued on, as callables that give the engine
#: or None once it is gone. `begin` is called by a checker, the lifecycle
#: verbs and the cascade: they know the host's backend and no engine.
_ENGINES = []
#: Host key → how many of Docksentry's own steps are at that container.
_IN_FLIGHT = {}
_FLIGHT_LOCK = threading.Lock()


def _know(engine):
    with _FLIGHT_LOCK:
        alive, known = [], False
        for ref in _ENGINES:
            e = ref()
            if e is None:
                continue
            alive.append(ref)
            known = known or e is engine
        if not known:
            try:
                alive.append(weakref.ref(engine))
            except TypeError:
                # An engine assembled by hand that takes no weak
                # reference.
                alive.append(lambda e=engine: e)
        _ENGINES[:] = alive


def _in_flight():
    with _FLIGHT_LOCK:
        return list(_IN_FLIGHT)


def _key_of(backend, name):
    """The host key of `name` on the host `backend` reaches."""
    return host_key(getattr(backend, "name", None) or LOCAL_HOST, name)


def begin(backend, name):
    """Docksentry is about to stop, start, restart or recreate `name` on
    `backend`'s host. A cleanup that waits hears of it now, one queued
    before `end` when it is queued. Returns what `end` takes. Never
    raises, and asks no daemon. A name that is not a non-empty string
    is not counted and gives None, which `end` ignores: None is also
    what a failed `begin` answers, and the local host's key for a name
    of None would be the same None, in flight for good."""
    try:
        if not isinstance(name, str) or not name:
            return None
        key = _key_of(backend, name)
        with _FLIGHT_LOCK:
            _IN_FLIGHT[key] = _IN_FLIGHT.get(key, 0) + 1
            engines = [ref() for ref in _ENGINES]
    except Exception:                                       # noqa: BLE001
        return None
    # Outside `_FLIGHT_LOCK`: `queue` reads `_in_flight` under the
    # engine's lock, so the two are never held in the other order.
    for engine in engines:
        if engine is not None and waiting(engine):
            touch(engine, key)
    return key


def end(key):
    """The step `begin` announced is over, however it went."""
    if key is None:
        return
    try:
        with _FLIGHT_LOCK:
            left = _IN_FLIGHT.get(key, 0) - 1
            if left > 0:
                _IN_FLIGHT[key] = left
            else:
                _IN_FLIGHT.pop(key, None)
    except Exception:                                       # noqa: BLE001
        pass


@contextlib.contextmanager
def touching(backend, name):
    """`begin` and `end` around a block."""
    key = begin(backend, name)
    try:
        yield
    finally:
        end(key)


def _backend(entry, n):
    return entry.checker_for[n](entry.hosts[n]).backend


def _running(backend, every=False):
    """The names `ps` lists (`ps -a` with `every`), or None when the host
    did not answer."""
    try:
        r = backend.ps(all=every, fmt="{{.Names}}", timeout=30)
    except Exception:                                       # noqa: BLE001
        return None
    if getattr(r, "returncode", 1) != 0:
        return None
    return {ln.strip() for ln in (r.stdout or "").splitlines()
            if ln.strip()}


def _snapshot(entry, names):
    for n in names:
        try:
            got = _running(_backend(entry, n))
        except Exception:                                   # noqa: BLE001
            got = None
        entry.seen[n] = got


def _inspect(backend, names):
    """`{name: (state, health, restarts, started, exit code)}` for the names
    found, or None when the host did not answer. Raises when `ps -a` lists
    a name the look gave no line for (the caller reads that as "answered,
    could not be read")."""
    try:
        r = backend.inspect(sorted(names), fmt=INSPECT_FMT, timeout=30)
    except Exception:                                       # noqa: BLE001
        return None
    rows = {}
    for ln in (getattr(r, "stdout", "") or "").splitlines():
        parts = ln.split("\t")
        if len(parts) < 5:
            continue
        # No exit code on the line is "unknown", never 0.
        rows[parts[0].strip().lstrip("/")] = (
            parts[1].strip(), parts[2].strip(), parts[3].strip(),
            parts[4].strip(), parts[5].strip() if len(parts) > 5 else "")
    missing = set(names) - set(rows)
    if missing:
        # A name with no line: gone, or the look broke for it (a
        # failed inspect still prints the lines it could). Only `ps -a`
        # tells; a name it lists did not get its line, and that look
        # cannot say anything about it.
        every = _running(backend, every=True)
        if every is None:
            return None
        lost = sorted(every & missing)
        if lost:
            raise ValueError("inspect gave no line for " + ", ".join(lost)
                             + " though ps -a lists it")
    return rows


class Track:
    """One container through the gate."""

    def __init__(self):
        self.sig = None
        self.since = None
        self.why = None
        self.restarted = False
        #: The restart count at the first look.
        self.count0 = None
        #: Ended for good (see `see`): out of the watch.
        self.finished = False

    def see(self, row, now, trusted, touched=True):
        """`touched`: Docksentry stopped, started or recreated this
        container since the cleanup was queued, or was at it then (the
        module docstring names who says so). One that is gone, or that
        exited with 0 with its restart count unchanged, and that is not
        touched, is a job that was meant to end: it leaves the watch. A
        touched one is a recreate in progress, one that ends at once (an
        update about to be rolled back, which needs the image the prune
        would take), or one stopped by hand.
        A gone one that this track has seen come back with a new start
        is not finished either: a container a supervisor starts again is
        gone between two starts and still flaps."""
        self.finished = False
        if row is None:
            if not touched and not self.restarted:
                self.finished = True
                return
            self.why, self.since = "down", None
            return
        state, health, restarts, started = row[:4]
        code = row[4] if len(row) > 4 else ""
        sig = (restarts, started)
        if self.count0 is None:
            self.count0 = restarts
        if self.sig is not None and sig != self.sig:
            self.restarted = True
            self.since = None
        self.sig = sig
        if state != "running":
            if (state == "exited" and code == "0" and not touched
                    and restarts == self.count0):
                self.finished = True
                return
            self.why, self.since = "down", None
            return
        if not trusted:
            if health == "unhealthy":
                self.why, self.since = "unhealthy", None
                return
            if health == "starting":
                self.why, self.since = "starting", None
                return
        if self.since is None:
            self.since = now

    def clean(self, now, stable):
        return self.finished or (self.since is not None
                                 and now - self.since >= stable)

    def reason(self):
        if self.restarted:
            return "restarted"
        return self.why or "starting"


def _poll(entry, tracks, trust, now, stable):
    """One look at every host. Returns (not clean: [key], no answer:
    {host name}, look broke: {host name})."""
    bad, down, unread = [], set(), set()
    for n in list(entry.hosts):
        try:
            checker = entry.checker_for[n](entry.hosts[n])
            backend = checker.backend
        except Exception:                                   # noqa: BLE001
            down.add(n)
            continue
        try:
            _look(entry, n, checker, backend, tracks, trust, now, stable,
                  bad, down)
        except Exception as e:                              # noqa: BLE001
            # The host answered, but what it said could not be read. Not
            # "did not answer": nothing says its containers are fine, so
            # the cleanup waits, and in the end names the host (C1
            # Nachtrag: not an empty list of containers).
            print(f"Queued cleanup: could not read the state on {n}: {e}")
            unread.add(n)
            for k in [k for k in tracks if split_host_key(k)[0] == n]:
                tracks.pop(k, None)
    return bad, down, unread


def _look(entry, n, checker, backend, tracks, trust, now, stable, bad,
          down):
    """`_poll` for host `n`: what is not clean goes into `bad`, a host
    that does not answer into `down`."""
    names = entry.seen.get(n)
    if names is None:
        names = _running(backend)
        if names is None:
            down.add(n)
            return
        entry.seen[n] = names
    touched = entry.touched_now()
    names = set(names) | {split_host_key(k)[1] for k in touched
                          if split_host_key(k)[0] == n}
    if not names:
        return
    rows = _inspect(backend, names)
    if rows is None:
        down.add(n)
        # What it showed before the gap is not evidence for after it.
        for nm in names:
            tracks.pop(host_key(n, nm), None)
        return
    for nm in sorted(names):
        key = host_key(n, nm)
        if key not in trust:
            try:
                trust[key] = bool(checker._is_trust_running(nm))
            except Exception:                               # noqa: BLE001
                trust[key] = False
        tr = tracks.setdefault(key, Track())
        tr.see(rows.get(nm), now, trust[key], key in touched)
        if not tr.clean(now, stable):
            bad.append(key)


def kick(engine):
    """Start the gate when a cleanup waits and nothing goes before it.
    Called at the end of `release_update`, by `queue` itself, by
    `selfupdate.start`'s hand-back (`kick_cleanup`), when the update
    queue is emptied without a release (`drop_queued_updates`), when a
    scheduled pass lets the drainer go (`let_drain_go`), by both sweeps
    (`sweep_queue`), and by the gate's own thread as it ends. Never
    raises."""
    try:
        with _lock(engine):
            entry = getattr(engine, "_queued_cleanup", None)
            if entry is None:
                return
            t = getattr(engine, "_cleanup_thread", None)
            if t is not None and t.is_alive():
                return
            if blocked(engine):
                return
            t = threading.Thread(target=_run, args=(engine, entry),
                                 name="cleanup-gate", daemon=True)
            engine._cleanup_thread = t
        t.start()
    except Exception as e:                                  # noqa: BLE001
        print(f"Queued cleanup could not start: {e}")


def _take(engine, entry):
    """Take `entry` off; False when it was no longer the waiting one."""
    with _lock(engine):
        if getattr(engine, "_queued_cleanup", None) is not entry:
            return False
        engine._queued_cleanup = None
        return True


def _deliver(entry, replies, everyone=False):
    """Each asker its hosts' replies (`everyone`: all of them)."""
    from container_flags import Outcome
    for channel, (deliver, names) in list(entry.wanted.items()):
        mine = tuple(r for r in replies
                     if everyone or _host_name(r.host) in names)
        if not mine:
            continue
        try:
            deliver(Outcome(mine))
        except Exception as e:                              # noqa: BLE001
            print(f"Queued cleanup: could not tell {channel}: {e}")


def drop(engine, key):
    """Take the waiting cleanup off and tell its askers why (`key`). For
    a stop and for a self-update's swap. Never raises."""
    try:
        from container_flags import Reply
        with _lock(engine):
            entry = getattr(engine, "_queued_cleanup", None)
            engine._queued_cleanup = None
        if entry is None:
            return False
        print(f"Queued cleanup dropped: {key}")
        _deliver(entry, (Reply(key, host=None, ok=False),), everyone=True)
        return True
    except Exception as e:                                  # noqa: BLE001
        print(f"Queued cleanup could not be dropped: {e}")
        return False


def _label(engine, key):
    """`` `web` @nas `` — how the drain names a container (UX2)."""
    try:
        return engine._key_display(key)
    except Exception:                                       # noqa: BLE001
        h, name = split_host_key(key)
        return f"`{name}`" if h == LOCAL_HOST else f"`{name}` @{h}"


def _failed_reply(engine, entry, bad, tracks):
    from container_flags import Reply
    t = engine._t
    parts = [t(f"cleanup_gate_{tracks[k].reason()}", name=_label(engine, k))
             for k in bad[:NAMED_MAX]]
    if len(bad) > NAMED_MAX:
        parts.append(t("cleanup_more", count=len(bad) - NAMED_MAX))
    return Reply("cleanup_gate_failed", {"containers": ", ".join(parts)},
                 host=None, ok=False)


def _prune(entry, hosts):
    import container_flags
    if not hosts:
        return ()
    return container_flags.cleanup(
        [entry.hosts[n] for n in hosts],
        checker_for=lambda h: entry.checker_for[_host_name(h)](h),
        guarded_run=lambda c: c.cleanup_images()).replies


def _run(engine, entry):
    """The gate's thread: the gate, then the next one.

    Whatever was queued while this gate pruned or told its result was
    kicked from this very thread — its own release, or a deliver asking
    again — and that kick found a gate alive and left it. So once the
    gate is done the thread steps down and kicks itself (C1 review: a
    second /cleanup during the prune was answered "queued" and then
    never ran, and every cleanup after it said busy with nothing
    running).
    """
    me = threading.current_thread()
    try:
        _gate(engine, entry)
    finally:
        try:
            with _lock(engine):
                if getattr(engine, "_cleanup_thread", None) is me:
                    engine._cleanup_thread = None
        except Exception:                                   # noqa: BLE001
            pass
        kick(engine)


def _gate(engine, entry):
    """The gate, on its own thread: see the module docstring."""
    from container_flags import Reply
    clock = getattr(engine, "_gate_clock", None) or time.monotonic
    sleep = getattr(engine, "_gate_sleep", None) or time.sleep
    for t in list(entry.snappers):
        t.join(60)
    stable = STABLE_SECONDS
    try:
        for n in entry.hosts:
            ck = entry.checker_for[n](entry.hosts[n])
            stable = int(getattr(ck, "CRASHLOOP_STABLE_SECONDS", stable))
            break
    except Exception:                                       # noqa: BLE001
        pass
    limit = gate_seconds(getattr(engine, "config", None))
    tracks, trust = {}, {}
    start = clock()
    me = threading.current_thread()
    last = None
    while True:
        if _being_stopped():
            drop(engine, "cleanup_queue_dropped_stopping")
            return
        with _lock(engine):
            if getattr(engine, "_queued_cleanup", None) is not entry:
                return
            # Read before `blocked`: a claim from here on counts.
            gen = _claims(engine)
            if blocked(engine):
                # An update goes first; its release starts this again,
                # from the beginning.
                if getattr(engine, "_cleanup_thread", None) is me:
                    engine._cleanup_thread = None
                return
        if gen is not None and last is not None and gen != last:
            # Something claimed and gave the lock back between two looks;
            # its release found this gate alive and left it. What that
            # update recreated is no crash: start over, a full window
            # (C1 review 4: a quick update at the very end failed the
            # gate with "`web` restarted").
            tracks.clear()
            trust.clear()
            start = clock()
        last = gen
        now = clock()
        try:
            bad, down, unread = _poll(entry, tracks, trust, now, stable)
        except Exception as e:                              # noqa: BLE001
            # Nothing of this look can be read, on any host.
            print(f"Queued cleanup: gate check failed: {e}")
            bad, down, unread = [], set(), set(entry.hosts)
            tracks.clear()
        if not bad and not unread and now - start >= stable:
            if engine.claim_update():
                if gen is not None and _claims(engine) > gen + 1:
                    # Something held the lock while this look ran — an
                    # update on a host looked at before a slow one can
                    # start and end inside it. What it recreated was not
                    # seen: start over, a full window.
                    engine.release_update(
                        after=getattr(engine, "_hand_on_selfupdate", None))
                    return
                if _ahead(engine):
                    # A scheduled pass began during this look: its hold
                    # (`hold_drain`) needs no lock, so `blocked` at the
                    # top of the turn could not see it, and its first
                    # batch would have found this prune holding the
                    # lock (C1 review 4, measured on 77fe105). Its end
                    # (`let_drain_go`) kicks this again.
                    engine.release_update(
                        after=getattr(engine, "_hand_on_selfupdate", None))
                    return
                if not _take(engine, entry):
                    engine.release_update()
                    return
                # From here it is the prune that holds the lock: a
                # scheduled pass that begins now waits for it
                # (`claim_update_behind_prune`), and the release below
                # takes the mark back.
                engine._pruning = True
                go = [n for n in entry.hosts if n not in down]
                replies, broke = [], None
                try:
                    try:
                        replies = list(_prune(entry, go))
                    except Exception as e:                  # noqa: BLE001
                        broke = Reply("cleanup_error",
                                      {"error": str(e)[:200]},
                                      host=None, ok=False)
                finally:
                    engine.release_update(
                        after=getattr(engine, "_hand_on_selfupdate", None))
                replies += [Reply("cleanup_gate_host_skipped", {"host": n},
                                  host=entry.hosts[n], ok=False)
                            for n in entry.hosts if n in down]
                print(f"Queued cleanup ran on {', '.join(go) or 'no host'}")
                _deliver(entry, replies, everyone=False)
                if broke is not None:
                    _deliver(entry, (broke,), everyone=True)
                return
            # Somebody claimed first: the next turn sees it and steps
            # aside, or tries again after the sleep.
        bad = [k for k in bad if k in tracks]
        # Clean and still here means somebody claimed first: the next
        # turn sees it and steps aside, or tries again. Never a message
        # that names nothing.
        if now - start >= limit and (bad or unread):
            if not _take(engine, entry):
                return
            print(f"Queued cleanup did not run: not clean after "
                  f"{int(now - start)} s: {', '.join(bad)}"
                  + (f"; state unreadable on {', '.join(sorted(unread))}"
                     if unread else ""))
            out = []
            if bad:
                out.append(_failed_reply(engine, entry, bad, tracks))
            if unread:
                # The containers' state could not be read on these hosts
                # (C1 Nachtrag): the host, not an empty list.
                out.append(Reply(
                    "cleanup_gate_unread",
                    {"hosts": ", ".join(f"`{n}`" for n in entry.hosts
                                        if n in unread)},
                    host=None, ok=False))
            _deliver(entry, tuple(out), everyone=True)
            return
        sleep(POLL_SECONDS)
