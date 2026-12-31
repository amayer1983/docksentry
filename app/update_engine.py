#!/usr/bin/env python3
"""UpdateEngine - neutral owner of the update-orchestration mutex.

v2 groundwork. The whole update flow (manual "Update all", single-container
updates, the scheduler's auto-update pass, self-updates, guarded cleanup)
serializes on ONE `threading.Lock` plus two state flags. Historically those
lived on `TelegramBot`, so any consumer that wanted to coordinate had to
reach into the bot's privates — awkward once a second front-end (Web UI,
later Discord) needs the same coordination.

This is the first, deliberately smallest step of moving the orchestration
into a neutral engine: the engine now OWNS the lock and the two flags, and
`TelegramBot` mirrors them through properties so every existing call site
keeps working unchanged. That was the first step; since then the batch,
the queue and its drainers, and the cleanup gate have moved in as well,
so this is no longer only the lock and flag owner.

The one hard invariant: there is exactly ONE lock object. The bot's
`_update_lock` is a read-only view onto `self.engine._update_lock`; nothing
constructs a second lock. A second lock would reopen the #53 TOCTOU window
(double-recreate), so identity here is load-bearing. Since P1 that one
object holds one lock per host (`HostLocks`): updates on different hosts
run side by side, one host never runs two, and the self-update and a
cleanup still take every host at once.
"""

import collections
import contextlib
import functools
import os
import threading
import time

from container_store import (LOCAL_HOST, HostScopedStore, entry_host,
                             host_key)
from errfmt import clip
import result_render
import update_result


def _being_stopped():
    """True once main.py's SIGTERM/SIGINT handler has begun
    (`selfupdate.stopping`, its first statement). Never raises."""
    try:
        import selfupdate
        return selfupdate.stopping.is_set()
    except Exception:                                       # noqa: BLE001
        return False


def pending_unwritten(t, pending_file, err, updated):
    """The sentence for a pending list that could not be rewritten:
    `pending.write` raised `err` (the data directory full, or not
    writable). `t` is the caller's translator.

    With something updated it is the scheduled pass's sentence: the
    updates ran and may still show as pending. With nothing updated (an
    update that was refused or failed, "I'll do it manually") that
    sentence would claim updates that did not happen. Then it only
    says that the list stays as it was."""
    return t("pending_write_failed" if updated else "pending_list_unwritten",
             path=os.path.dirname(pending_file) or pending_file,
             error=getattr(err, "strerror", None) or clip(err))


def unwritten_once(said, key, updated):
    """Whether the sentence for a list that could not be written is to be
    said now, in a pass or a drain that remembers what it said in the set
    `said` (None: no memory, always).

    Once per `key` and kind, not once: "the updates ran" is the stronger
    sentence and must not be swallowed because a host that updated nothing
    said its weaker one first. A host that updated says its sentence
    unless it was said; one that updated nothing says its own only when
    neither was. So the pass or drain says "the updates ran" whenever one
    of its hosts or entries updated, whatever the order they come in."""
    if said is None:
        return True
    ran, idle = (key, True), (key, False)
    if updated:
        if ran in said:
            return False
        said.add(ran)
        return True
    if ran in said or idle in said:
        return False
    said.add(idle)
    return True


def _write_or_error(pending_file, entries):
    """`pending.write`, answering the OSError of a write that failed
    (None when it was written) instead of raising it."""
    import pending as _pending
    try:
        _pending.write(pending_file, entries)
    except OSError as e:
        return e
    return None


def _host_of_key(key):
    """The host a queue key names: `web` → local, `nas/web` → nas."""
    from container_store import split_host_key
    return split_host_key(key)[0] or LOCAL_HOST


def _claim_host_names(keys=None, hosts=None):
    """The host names a claim with `keys` (container keys) and `hosts`
    (names or `ManagedHost`s) is for, or None for the whole lock — which
    is also what a claim naming nothing gets. Module functions, these
    few, for the stand-in engines the tests build by borrowing the
    door's methods: a borrowed method still finds them."""
    names = {host_name_of(h) for h in (hosts or ())}
    names |= {_host_of_key(k) for k in (keys or ())}
    return frozenset(names) or None


def _place_on_host(queue, key):
    """`key`'s 1-based place among the entries of its own host in
    `queue` — the place it waits in, since every host works its own
    entries off (P1). Read under the queue's lock. On one host it is the
    place in the whole queue, as it always was."""
    host = _host_of_key(key)
    place = 0
    for k in queue:
        if _host_of_key(k) == host:
            place += 1
        if k == key:
            return place
    return place


def _group_places(engine, keys):
    """`{key: (group id, place)}` for the keys that are in a group on
    their host. Read before the queue's lock is taken. A module
    function, like `_members_behind`, for the engines the tests borrow
    the queue with. A host whose groups cannot be read gives nothing:
    the order is a courtesy."""
    from container_store import split_host_key
    out = {}
    keys = list(dict.fromkeys(keys))
    for h in dict.fromkeys(split_host_key(k)[0] for k in keys):
        try:
            groups = host_store(engine, h).get_groups() or {}
        except Exception:                               # noqa: BLE001
            continue
        position = {}
        for gid, g in groups.items():
            for pos, cname in enumerate(g.get("containers") or []):
                position[cname] = (gid, pos)
        for k in keys:
            host, name = split_host_key(k)
            if host == h and name in position:
                out[k] = position[name]
    return out


def _members_behind(queue, added, places):
    """A member queued earlier goes behind its group's head queued now.

    For each key just added that is in a group (`places`: key -> (group
    id, place)): the entries of the same group on the same host that
    stand before it and have a later place in the group move to right
    behind it, in their group order. Nothing else changes its place.
    Called under the queue's lock."""
    for k in added:
        if k not in places or k not in queue:
            continue
        gid, pos = places[k]
        host = _host_of_key(k)
        idx = queue.index(k)
        movers = []
        for q in queue[:idx]:
            if q in added:
                continue        # a request's own order is `_in_group_order`'s
            qp = places.get(q)
            if qp is None:
                continue
            if _host_of_key(q) == host and qp[0] == gid and qp[1] > pos:
                movers.append(q)
        if not movers:
            continue
        movers.sort(key=lambda q: places[q][1])
        for q in movers:
            queue.remove(q)
        at = queue.index(k) + 1
        queue[at:at] = movers


def _host_busy(engine, name):
    """True while `name` is held on `engine`'s lock — on its own, or
    with everything. A plain lock (a stand-in engine) is the whole lock."""
    lock = engine._update_lock
    if not hasattr(lock, "holds"):
        return lock.locked()
    return lock.holds(host_name_of(name))


def _kick_free_hosts(engine):
    """Start a drainer for every host with queued entries that nobody
    holds (P1). An entry queued on a free host — a request spanning a
    busy host and a free one goes on the queue whole — would otherwise
    wait for some release elsewhere, or for the next sweep. Never
    raises; an engine without a drainer has nothing to start."""
    kick = getattr(engine, "kick_drain", None)
    qlock = getattr(engine, "_update_queue_lock", None)
    if kick is None or qlock is None:
        return
    try:
        with qlock:
            hosts = dict.fromkeys(_host_of_key(k)
                                  for k in engine._update_queue)
        free = {h for h in hosts if not _host_busy(engine, h)}
        if free:
            kick(hosts=free)
    except Exception as e:                                  # noqa: BLE001
        print(f"Queue drain could not start: {clip(e)}")


def host_name_of(host):
    """The host NAME for `host`, which may be a `ManagedHost`, a plain
    name, or None (→ the local host)."""
    if host is None:
        return LOCAL_HOST
    if isinstance(host, str):
        return host or LOCAL_HOST
    return getattr(host, "name", None) or LOCAL_HOST


def host_store(owner, host):
    """The container-state view `owner` must use for `host` (#7).

    `owner` is anything carrying a `.store` and (optionally) a `.hosts`
    registry — the `UpdateEngine`, the `TelegramBot`, or one of the
    duck-typed stand-ins the tests drive the shared orchestration with.
    A free function rather than a method precisely because of that: the
    orchestration runs with several different kinds of `self`, and none
    of them should have to grow a resolver method to take part.

    **Single-host installs get the RAW store back**, not a
    `HostScopedStore(store, "local")`. The two are equivalent for keys —
    local keys are unprefixed either way — but not for reads: the scoped
    view *filters* lists and drops member-less groups. Handing back the
    raw object is what makes "a one-host install behaves exactly as it
    did, byte for byte" a structural property instead of a promise.

    With several hosts managed the registry's own per-host view is used
    (that is what `hosts.build_hosts` built it for); a host the registry
    doesn't know — a stale `pending_updates.json` entry naming a host
    that has since left `DOCKER_HOSTS` — still gets a correctly scoped
    view rather than silently writing to another host's keys.
    """
    store = owner.store
    registry = getattr(owner, "hosts", None)
    if registry is None or not getattr(registry, "is_multi", False):
        return store
    name = host_name_of(host)
    managed = registry.get(name)
    scoped = getattr(managed, "store", None) if managed is not None else None
    return scoped if scoped is not None else HostScopedStore(store, name)


def _wait(seconds, engine=None):
    """Sit out `seconds`, unless the engine was handed another way to wait.

    A module function rather than a method, because several of these
    methods are driven with a stand-in `self` — `test_cooldown.py` calls
    `UpdateEngine._maybe_cooldown(bot, …)` — and a stand-in has none of
    our methods. Those harnesses patch `time.sleep` and keep working,
    while an engine built with `sleep=` uses what it was given. Two of
    the suite's slowest procedures were sitting out real cooldowns to
    prove arithmetic.
    """
    import time as _t
    (getattr(engine, "_sleep", None) or _t.sleep)(seconds)


def _now(engine=None):
    """The engine's clock, for how long ago the last recreate finished.

    Monotonic, and injectable next to `_sleep` for the same reason: a
    check that a queued container waits the right number of seconds
    must not depend on how fast the machine running it is.
    """
    import time as _t
    return (getattr(engine, "_clock", None) or _t.monotonic)()


def _raised_words(engine, u, e):
    """What an update that raised `e` says, on every surface: the batch's
    line, the card the other channels get, and the tap's own result. A
    Python OSError for a full disk (ENOSPC) is a write on the machine
    Docksentry runs on — the CLI's own words for a full disk on the
    update's host come back as text, not raised. Said bare, "[Errno 28]
    No space left on device" under a remote container read as that
    host's disk (delta audit over F13). So it names the local folder and
    what to do; for a remote container also that it is not that host's
    disk, for a local one not, as that host is this machine (delta audit
    over F14)."""
    import errno
    if isinstance(e, OSError) and e.errno == errno.ENOSPC:
        data = getattr(getattr(engine, "config", None), "data_dir", "") or ""
        where = os.path.dirname(e.filename) if isinstance(
            getattr(e, "filename", None), str) and e.filename else ""
        if data and (not where or where == data
                     or where.startswith(data.rstrip("/") + "/")):
            where = data
        try:
            return engine._t(
                "update_raised_full_here" if entry_host(u) == LOCAL_HOST
                else "update_raised_local_full", name=u["name"],
                path=where or data or "/data")
        except Exception:                                   # noqa: BLE001
            pass
    return clip(e)


def _may_prune_local(engine, u_host):
    """Whether a batch for `u_host` may prune the LOCAL disk between its
    updates (the proactive prune in `_process_update_batch`).

    That prune measures and cleans this machine, and `docker image prune
    -a` goes by when an image was built, not when it was pulled: run
    while another update on this machine is between its pull and its
    run, it can delete the image that update is about to start (why
    `cleanup_guarded` takes the whole lock). Until P1 every batch held
    the whole lock, so that other update could not exist. Now a batch for
    another host prunes this machine only while the lock is held whole —
    the scheduled pass — and a batch for this machine holds this machine
    itself. A module function for the stand-in `self`s the tests drive
    the batch with, as `_report_result` is.
    """
    if u_host in (None, "", LOCAL_HOST):
        return True
    return bool(getattr(getattr(engine, "_update_lock", None), "whole", True))


def _kick_waiting_cleanup(engine):
    """`UpdateEngine.kick_cleanup` for the stand-in `self`s the tests
    drive `release_update` with. Never raises."""
    if getattr(engine, "_queued_cleanup", None) is None:
        return
    try:
        import cleanup_queue
        cleanup_queue.kick(engine)
    except Exception as e:                                  # noqa: BLE001
        print(f"Queued cleanup could not start: {clip(e)}")


def _cleanup_must_wait(engine):
    """Whether a cleanup asked for now goes behind something even though
    no host is held (C1): a queued cleanup waits (one asked for now must
    not prune past its gate), or updates are queued — unless the drain is
    held, which is the scheduled pass keeping its taps for after it, and
    its own cleanups belong to the pass. Never raises.

    Only the pass's own, though: those run on the thread that holds the
    drain (`hold_drain`). Any other cleanup during a pass waits for its
    end, as docs/configuration.md says (F4, A88). Measured on a5b226e: a
    /cleanup between two hosts' batches pruned at once, holding every
    host, and the next host's batch could not claim its own."""
    try:
        if getattr(engine, "_queued_cleanup", None) is not None:
            return True
        if getattr(engine, "_drain_holds", 0):
            return not _holds_drain_here(engine)
        return bool(engine.has_queued_updates())
    except Exception:                                       # noqa: BLE001
        return False


def _holds_drain_here(engine):
    """Whether this thread holds the drain (`hold_drain`). An engine that
    keeps no list of holders (one assembled by hand) answers yes, as
    every hold did before F4."""
    holders = getattr(engine, "_drain_holders", None)
    return holders is None or threading.get_ident() in holders


def _result_line(engine, r):
    """`r` (an `update_result.Result`) in Telegram's words: the line the
    batch, the drain and the tap have always said. `engine`'s `_t` words
    the translated ones and its `_display_name` names the container, both
    asked only when the line needs them. A module function for the
    stand-in `self`s the tests drive the batch with, as `_report_result`
    is."""
    def t(key, **kw):
        # A stand-in `engine` without `_t` of its own words them as the
        # engine does: in `engine.config`'s language, English without
        # one. Since B18 a skipped, held or host-gone line asks too.
        own = getattr(engine, "_t", None)
        if own is None:
            return UpdateEngine._t(engine, key, **kw)
        return own(key, **kw)

    return result_render.telegram(
        r, t, lambda entry: engine._display_name(entry))


def _report_result(engine, name, image, success, detail, source_url=""):
    """One finished container, out through the seam.

    The engine used to hold `notifier` and call it directly, with no
    reference to `broadcast` anywhere in the file, so which channels
    heard a finished container was settled by whatever happened to be
    reachable rather than by anyone deciding. It has one now, set by
    `main.py` right after the seam is built. The seam keeps today's cadence
    exactly (a card per container on the plugins, the whole batch in one
    Telegram message) and puts that choice in one readable place.

    A module function, not a method: `test_update_policy.py` and
    `test_manual_update_gates.py` drive `_process_update_batch` with a
    stand-in `self` that has none of our methods, and a report is not
    worth an AttributeError.
    """
    seam = getattr(engine, "broadcast", None)
    if seam is not None:
        seam.update_result(name, image, success, detail,
                           source_url=source_url)
        return
    notifier = getattr(engine, "notifier", None)
    if notifier:
        notifier.send_update_result(name, image, success, detail,
                                    source_url=source_url)


class HostLocks:
    """The update lock, one per host (P1).

    Until P1 this was a single `threading.Lock`, and an update on one
    host made every other host wait: tapping `web @nas` while the local
    batch ran queued it behind containers it has nothing to do with.

    It still looks like that lock to everybody who takes it whole —
    `acquire`, `release`, `locked`, `with` — and taken whole it is every
    host at once: the self-update, a cleanup, the scheduled pass, the
    automatic self-update check. `try_hosts(names)` takes those hosts and
    nothing else, all of them or none, never waiting; `release_hosts`
    gives them back. A host is never held twice; nothing is taken whole
    while a host is held, and no host while it is held whole.

    One condition guards the state, so `acquire(blocking=True)` (what a
    `with` does, and what the tests' holders do) waits for everything to
    be free, as the old lock did.
    """

    def __init__(self):
        self._cond = threading.Condition(threading.Lock())
        self._whole = False
        self._hosts = set()
        #: Every claim that won, whole or by host. Only counted: a
        #: queued cleanup's gate tells by it whether something held the
        #: lock while it looked, even if it is free again (C1 review).
        self.claims = 0

    def _free(self):
        return not self._whole and not self._hosts

    def acquire(self, blocking=True, timeout=-1):
        with self._cond:
            if blocking:
                ok = self._cond.wait_for(
                    self._free, None if timeout is None or timeout < 0
                    else timeout)
            else:
                ok = self._free()
            if ok:
                self._whole = True
                self.claims += 1
            return ok

    def release(self):
        with self._cond:
            if not self._whole:
                raise RuntimeError("release unlocked lock")
            self._whole = False
            self._cond.notify_all()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False

    def locked(self):
        """True while anything is held: the whole lock or any host."""
        with self._cond:
            return not self._free()

    @property
    def whole(self):
        """True while it is held whole."""
        with self._cond:
            return self._whole

    def try_hosts(self, names):
        """Take every host in `names`, or none of them. Never waits."""
        names = set(names)
        with self._cond:
            if self._whole or (self._hosts & names):
                return False
            self._hosts |= names
            self.claims += 1
            return True

    def release_hosts(self, names):
        """Give back hosts `try_hosts` took. Raises RuntimeError, as a
        plain lock does, for one that is not held."""
        names = set(names)
        with self._cond:
            if not names <= self._hosts:
                raise RuntimeError("release of a host that is not held")
            self._hosts -= names
            self._cond.notify_all()

    def holds(self, name):
        """True while `name` is held, on its own or with everything."""
        with self._cond:
            return self._whole or name in self._hosts

    def held_hosts(self):
        """The hosts held one by one (a copy); empty when held whole."""
        with self._cond:
            return set(self._hosts)


#: Per thread: whether this thread's last batch pruned (see
#: `UpdateEngine._batch_cleaned`). Keyed by engine inside, since one
#: thread may drive more than one engine (the tests do).
_BATCH = threading.local()

#: Per thread: the status message of the queue drain running on it
#: (`_DrainStatus`, UX1), keyed by engine like `_BATCH`.
_DRAIN = threading.local()


def _engine_multi(engine):
    """True once `engine` manages more than the local host."""
    return bool(getattr(getattr(engine, "hosts", None), "is_multi", False))


#: A batch's open status, handed to the drain of its host (UX6): the
#: status, the batch's result lines, how many containers it had.
_Offer = collections.namedtuple("_Offer", ("status", "lines", "done"))


def _note_job(engine, key, num, total):
    """The batch on `key`'s host is at its `num`-th of `total`
    containers, `key` (UX6). Never raises: it is said, not decided on.
    A module function, like `_kick_free_hosts`: the tests' stand-in
    engines borrow the batch, and a borrowed method finds it."""
    lock = getattr(engine, "_update_queue_lock", None)
    if lock is None:
        return
    try:
        with lock:
            jobs = getattr(engine, "_jobs", None)
            if jobs is None:
                jobs = engine._jobs = {}
            jobs[_host_of_key(key)] = (key, num, total)
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not note the running update: {clip(e)}")


def _forget_jobs(engine, hosts=None):
    """Nothing runs on `hosts` any more (None: on any). The end of a
    batch says it, and every release of the lock says it again, so a
    batch that raised out leaves no stale job behind. Never raises."""
    lock = getattr(engine, "_update_queue_lock", None)
    if lock is None:
        return
    try:
        with lock:
            jobs = getattr(engine, "_jobs", None) or {}
            for h in (list(jobs) if hosts is None else hosts):
                jobs.pop(h, None)
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not forget the running update: {clip(e)}")


def _note_batch(engine, keys):
    """The claim just taken is a batch of these `keys` (a request with
    more than one container). Remembered per host until the claim goes
    back, so a second "Update all" for the same containers can be told
    once that the batch is running. Never raises."""
    lock = getattr(engine, "_update_queue_lock", None)
    if lock is None or len(keys) < 2:
        return
    try:
        with lock:
            batches = getattr(engine, "_batch_keys", None)
            if batches is None:
                batches = engine._batch_keys = {}
            for h in {_host_of_key(k) for k in keys}:
                batches[h] = frozenset(keys)
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not note the running batch: {clip(e)}")


def _forget_batches(engine, hosts=None):
    """The claim on `hosts` (None: all) went back: its batch is over."""
    lock = getattr(engine, "_update_queue_lock", None)
    if lock is None:
        return
    try:
        with lock:
            batches = getattr(engine, "_batch_keys", None) or {}
            for h in (list(batches) if hosts is None else hosts):
                batches.pop(h, None)
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not forget the running batch: {clip(e)}")


#: How long a scheduled pass waits for a cleanup's prune that holds the
#: lock (`claim_update_behind_prune`), in seconds, over all its hosts
#: together: the limit one `docker image prune` is given
#: (`cleanup_images`). Chosen while the pass still ran on the scheduler's
#: loop and kept it waiting: no longer than the prune itself may take on
#: one host. The pass has a thread of its own since 3.0.0-beta.4; the
#: limit is unchanged.
PRUNE_WAIT_MAX = 180
#: …and how long between two looks.
PRUNE_WAIT_POLL = 2


def _prune_over(engine):
    """The whole lock goes back: a cleanup's prune that held it is over
    (`cleanup_guarded`, the gate of `cleanup_queue`). Never raises."""
    try:
        if getattr(engine, "_pruning", False):
            engine._pruning = False
    except Exception:                                       # noqa: BLE001
        pass


def _in_running_batch(engine, keys):
    """True when `keys` are the very keys of a batch that holds its
    hosts' claim right now: the same "Update all" asked again. A
    request for some of them, or for more, is not: those are queued
    (Q16i), as they were."""
    lock = getattr(engine, "_update_queue_lock", None)
    if lock is None:
        return False
    with lock:
        batches = getattr(engine, "_batch_keys", None) or {}
        return bool(keys) and all(
            batches.get(_host_of_key(k)) == frozenset(keys) for k in keys)


class _DrainStatus:
    """One drain run's status message in Telegram (UX1).

    A drained entry used to say "Updating `web`…", its result and maybe
    "all done", each as a message of its own: a queue of six was twelve
    messages or more, each one notifying. Now the first entry opens one
    message, every entry after it is added to that message by editing
    it, and the end of the drain closes it with a short line; a failure
    is said at once.
    The other channels hear nothing new: their cards come from the
    batch, the drain's own sentences (`_say_drain`, a skipped entry)
    still go to every channel.

    `host` is the drainer's (None: the head of the queue on each turn);
    the entries still queued for it are shown as waiting. With several
    hosts managed, its headings name that host and its lines carry no
    `@host` (UX6).

    `offer` is the open status of the batch these entries were queued
    behind (`UpdateEngine.offer_status`, UX6): this run goes on in that
    message, after the batch's lines, and closes it with one line over
    both, instead of a message of its own. A tap behind "Update all" was
    four messages that notify — the batch's opening and closing, the
    drain's opening and closing — and is two now.
    """

    def __init__(self, engine, host, offer=None):
        self.engine = engine
        self.host = host
        self.lines = []
        self.done = 0
        self.all_done = False
        self.status = None
        self.running = None
        #: The batch's lines and count this run carries on (`offer`).
        self.prior = []
        self.prior_done = 0
        #: The host its headings name: one of several (UX6).
        self.one = host if (host and _engine_multi(engine)) else None
        if offer is not None:
            self.status = offer.status
            self.prior = list(offer.lines)
            self.prior_done = offer.done

    def _name(self, key):
        from live_status import strip_host
        return strip_host(self.engine._key_display(key), self.one)

    def _waiting(self):
        return [self._name(k)
                for k, _s in self.engine.queued_updates()
                if self.host is None or _host_of_key(k) == self.host]

    def _lines(self, extra=()):
        raw = self.prior + self.lines + list(extra)
        return [(self.one, raw)] if self.one else raw

    def _show(self, running=None):
        waiting = self._waiting()
        done = self.prior_done + self.done
        total = done + (0 if running is None else 1) + len(waiting)
        self.status.step(self._lines(), running, waiting, done, total)

    def starting(self, key):
        if self.status is None:
            from live_status import BatchStatus
            seam = self.engine._seam()
            tg = getattr(seam, "telegram", None)
            if tg is not None and not getattr(tg, "enabled", False):
                tg = None
            self.status = BatchStatus(tg, t=self.engine._t,
                                      say=seam.update_line, host=self.one)
        self.running = key
        self._show(self._name(key))

    def result(self, line):
        self.running = None
        self.lines.append(line)
        self.done += 1
        if self.status is not None:
            self._show()

    def note(self, line):
        self.lines.append(line)
        if self.status is not None:
            self._show()

    def skipped(self, key, text):
        """`key` did not run after all, and `text` said why to every
        channel. Only when it had been shown running; nothing else of
        this run saw it."""
        if self.status is not None and self.running == key:
            self.running = None
            self.lines.append(text)
            self._show()

    def close(self):
        """The last edit and the closing line, once per drain run.
        Nothing when no entry of it started."""
        if self.status is None:
            return
        try:
            t = self.engine._t
            head = (t("update_result_on", host=self.one) if self.one
                    else t("update_result"))
            summary = self.engine.summarize(t, head,
                                            self.prior + self.lines)
            extra = []
            if self.all_done:
                extra.append(t("update_all_done"))
                summary += "\n" + extra[-1]
            lines = self._lines(extra)
            if not self.done and not self.prior_done:
                # Nothing of it ran (held at the batch's own check): the
                # sentence that said so was the message that notified.
                self.status.settle(head, lines)
                return
            self.status.close(head, lines, summary)
        except Exception as e:                              # noqa: BLE001
            print(f"Queue status message could not be closed: {clip(e)}")


class UpdateEngine:
    def _t(self, key, **kw):
        """A user-facing line, in the configured language.

        The batch report is read by people in a chat, so its words belong
        in the shared translations like everyone else's (#63). Resolved
        per call from `config.language`, so `/lang` applies at once — the
        same shape `UpdateChecker._t` uses.
        """
        from i18n import get_translator
        lang = getattr(getattr(self, "config", None), "language", "en") or "en"
        return get_translator(lang)(key, **kw)

    def __init__(self, config, store, link_resolver=None, hosts=None,
                 sleep=None):
        self.config = config
        self.store = store
        #: How the engine waits. Injectable for the same reason the
        #: Discord gateway and the REST client take one: the cooldown
        #: between recreates and the pause between containers in a group
        #: are real seconds, and the tests that exercise them were
        #: sitting out 170 of the suite's 362 seconds to prove
        #: arithmetic. Production passes nothing and gets time.sleep.
        self._sleep = sleep
        # Every managed host (#7). None — or a registry holding only the
        # local host — means single-host, and then `_store_for` hands back
        # the raw store for every lookup, so not one byte of what this
        # engine reads or writes changes.
        self.hosts = hosts
        # Neutral repo/changelog link resolution (#52). The engine owns the
        # single LinkResolver so its `_enrich_with_source_url` and the bot's
        # direct link calls resolve through the SAME instance — the bot sets
        # `self.link_resolver = self.engine.link_resolver` rather than
        # building a second one. `LinkResolver(store, config)` is the exact
        # shape the bot built before, so this is behaviour-preserving. Lazy
        # import mirrors the bot's proven pattern and sidesteps any cycle.
        from link_resolver import LinkResolver
        # The registry goes in too (#7): an update's `host` then reaches the
        # container reads that resolve its link, instead of every one of
        # them asking the machine Docksentry happens to run on.
        self.link_resolver = link_resolver or LinkResolver(store, config,
                                                           hosts=hosts)
        # Single mutex guarding ALL update flows — manual "Update all"
        # (run_updates, bot thread), single-container update
        # (_run_single_update, bot thread), major-confirm update, AND the
        # scheduler's auto-update pass (handle_autoupdates, scheduler
        # thread). acquire(blocking=False) makes the check-and-claim atomic
        # (the old bool had a TOCTOU window) and covers every entry point.
        # Per host since P1 (`HostLocks`): an update claims the hosts it
        # touches, and what needs everything — the self-update, a
        # cleanup, the scheduled pass — takes it whole.
        self._update_lock = HostLocks()
        # A /selfupdate requested while the lock is held (container batch
        # in progress) is queued instead of killing the batch mid-flight
        # (#2, @famewolf). Holds the 1-tuple `(target,)` or None.
        self._queued_selfupdate = None
        #: A cleanup asked for while updates ran, waiting for them and
        #: then for its gate (`cleanup_queue`, C1): None, or its
        #: `cleanup_queue.Entry`. The thread that runs the gate, and the
        #: lock both are read and set under.
        self._queued_cleanup = None
        self._cleanup_thread = None
        self._cleanup_lock = threading.Lock()
        #: The gate's clock and sleep; None is time.monotonic/time.sleep.
        self._gate_clock = None
        self._gate_sleep = None
        # Container updates tapped while the lock was held. Before this,
        # they were answered with "an update is already running" and then
        # thrown away, so tapping four containers in the notification ran
        # exactly one and silently dropped three — you had to come back
        # and tap each of them again once the previous had finished.
        #
        # Bounded, because a queue somebody can fill by tapping is a queue
        # somebody can fill by tapping. In memory on purpose and never
        # persisted: a restart losing it is honest and the entries are
        # still in the pending list, whereas a queue surviving a restart
        # would start updating containers on boot without anyone asking.
        # What must not happen is losing it *silently* — the drain says
        # what it is dropping and why.
        self._update_queue = []
        self._update_queue_lock = threading.Lock()
        #: The threads working the queue off, one per host at most
        #: (`kick_drain`, P1): `{host name: thread}`. Read and set under
        #: `_update_queue_lock`. Read with getattr wherever it is read,
        #: so an engine assembled by hand without `__init__` simply has
        #: none running. `_drainer` names one of them, or None.
        self._drainers = {}
        #: How many holds keep the drainer back (`hold_drain`), and the
        #: kick that landed while one did: None, or `(after,)`. Both under
        #: `_update_queue_lock`.
        self._drain_holds = 0
        self._held_kick = None
        #: The threads those holds were taken on, one entry per hold.
        self._drain_holders = []
        #: The local host's checker, for an engine built without a host
        #: registry. The drainer needs one for a local key and has nobody
        #: to hand it one; with a registry (main.py always passes one)
        #: the registry's local host answers and this stays None.
        self.local_checker = None
        #: The shared self-update context (`selfupdate.Context`), set by
        #: main.py. The drainer hands a self-update that queued behind
        #: one of its entries on through it, as every front end does
        #: after its own release.
        self.selfupdate_ctx = None
        #: key -> when it was queued, for the 'already queued' answer
        #: and for /status. Cleared with the entry it belongs to.
        self._queued_at = {}
        #: `{key: when it was queued}` for the entries a drain took and
        #: has not reported yet, so the report can ask the update history
        #: "since then" (Q16i). Per key since P1: with a drainer per host,
        #: one "last taken" was the other host's entry as often as not.
        self._last_taken = {}
        #: `{host: (host, group, name, when)}` of the last recreate on
        #: each host (`_process_update_batch`), for the wait a single
        #: update owes the one before it (`_wait_after_last_recreate`).
        #: Per host since P1: a cooldown protects its own machine.
        self._last_recreate = {}
        # Which container the held lock is currently busy with, and what
        # it is moving to: `{host key: target version}`. `update_running`
        # above already says "an update is in flight" but cannot say for
        # whom, which is why the yellow "update" badge kept claiming an
        # update was merely *available* while the log said it was running
        # (#2, @LeeNX). This is that same fact with the name attached —
        # not a second source of truth: it is written only between the two
        # lines that call `update_container`, so it is empty whenever the
        # lock is free. In memory and never persisted, for the same reason
        # the queue is not: a restart mid-update leaves the crash-recovery
        # journal to sort it out, and a stale "updating…" surviving a
        # reboot would be a lie the UI could never clear.
        self._updating = {}
        # True from right before the helper container is launched (and
        # down again if it does not start, or does not stop this process
        # — Q16i) — the process is about to be stopped, so the wrapper
        # keeps the update lock held (nothing may start an update in the
        # final seconds), and nothing is queued (Q16h; the queue itself
        # checks it under its lock since Q16i).
        self._swap_in_flight = False
        # Notifier (Discord/webhook fan-out) — single-sourced here so the
        # orchestration methods that moved off the bot (_process_update_batch)
        # can reach it, while the bot mirrors it through a property. Set by
        # main.py after init (bot.notifier = Notifier(config), which writes
        # through to here). Defensive default so the attribute always exists.
        self.notifier = None
        #: The all-channel seam. Set by main.py right after it is built;
        #: `_report_result` prefers it and falls back to `notifier` for
        #: the engines the tests construct on their own.
        self.broadcast = None

    #: How many containers the queue holds. It used to be ten, sized for
    #: taps. Since Q16 a whole "Update all" goes on it when the lock is
    #: busy, and one host's batch alone can be bigger than ten: my own
    #: local host runs 20 containers (`docker ps`, 21.11.2026). Two such
    #: batches back to back are 40; fifty holds them and a few taps on
    #: top. A batch that does not fit is still answered as a whole.
    UPDATE_QUEUE_MAX = 50

    def enqueue_update(self, key):
        """Queue a container key. Returns its 1-based position, or 0 when
        it is already queued, or -1 when the queue is full, or -2 while a
        self-update swaps, or -3 while this process is being stopped
        (nothing goes on then).

        The swap flag is read here, under the queue's lock, and not only
        by the caller beforehand: a request that had passed the caller's
        look when the swap began went onto the queue after the swap had
        named and dropped it, and the restart took it unnamed (Q16i,
        measured on 2ddd2a0). The swap raises the flag before its drop
        takes this lock, so an entry is either named by the drop or
        refused here.

        The stop the same way (fifth review of the self-update edge
        cases): an update that ends in the stop keeps the lock and names
        the queue it leaves, and a request after that was answered
        "queued — position 1" and went with the process unnamed — the
        sweep returns early while the lock is held (measured on ef42cf3).
        main.py raises `selfupdate.stopping` before anything else, so an
        entry is either on the queue before the stop's drop takes this
        lock, or refused here."""
        places = _group_places(self, [key] + list(self._update_queue))
        with self._update_queue_lock:
            if getattr(self, "_swap_in_flight", False):
                return -2
            if _being_stopped():
                return -3
            if key in self._update_queue:
                return 0
            if len(self._update_queue) >= self.UPDATE_QUEUE_MAX:
                return -1
            self._update_queue.append(key)
            # When it went in, so the "already queued" answer can say
            # since when. Without it that message reads as a correction
            # — "you already pressed this" — to somebody pressing a
            # button for the first time, which is how a queue entry
            # stranded from the previous day looked on my
            # own instance on 23.10.2026.
            self._queued_at[key] = time.time()
            _members_behind(self._update_queue, [key], places)
            return _place_on_host(self._update_queue, key)

    def enqueue_updates(self, keys):
        """Queue several keys as one request: all of them or none.

        `{key: answer}` with `enqueue_update`'s answers — the 1-based
        position, 0 for a key already queued, -1 for a key that needed a
        place it did not get, -2 for every key while a self-update swaps,
        -3 for every key while this process is being stopped. When the
        new keys do not all fit, none of them goes in and each of them
        gets -1: half a request on the queue is a request nobody made. A
        key named twice is one entry.
        """
        out = {}
        places = _group_places(self, 
            list(dict.fromkeys(keys)) + list(self._update_queue))
        with self._update_queue_lock:
            if getattr(self, "_swap_in_flight", False):
                # As `enqueue_update`: none of it while a swap runs (-2).
                return {k: -2 for k in dict.fromkeys(keys)}
            if _being_stopped():
                # As `enqueue_update`: none of it in a stop (-3).
                return {k: -3 for k in dict.fromkeys(keys)}
            new = []
            for k in dict.fromkeys(keys):
                if k in self._update_queue:
                    out[k] = 0
                else:
                    new.append(k)
            if len(self._update_queue) + len(new) > self.UPDATE_QUEUE_MAX:
                for k in new:
                    out[k] = -1
                return out
            now = time.time()
            for k in new:
                self._update_queue.append(k)
                self._queued_at[k] = now
            _members_behind(self._update_queue, new, places)
            for k in new:
                out[k] = _place_on_host(self._update_queue, k)
        return out

    def queued_hosts(self):
        """The hosts with something on the queue, in the order their
        first entry stands."""
        with self._update_queue_lock:
            return list(dict.fromkeys(_host_of_key(k)
                                      for k in self._update_queue))

    def take_queued_update(self, host=None):
        """Pop the next queued key — the next of `host`'s, when given —
        or None."""
        with self._update_queue_lock:
            for i, k in enumerate(self._update_queue):
                if host is None or _host_of_key(k) == host:
                    break
            else:
                return None
            key = self._update_queue.pop(i)
            taken = getattr(self, "_last_taken", None)
            if not isinstance(taken, dict):
                taken = self._last_taken = {}
            taken[key] = self._queued_at.pop(key, None)
            return key

    def _taken_since(self, key):
        """When the entry the drain took for `key` was queued, or None;
        forgotten once asked."""
        lock = getattr(self, "_update_queue_lock", None)
        with (lock if lock is not None else contextlib.nullcontext()):
            taken = getattr(self, "_last_taken", None)
            if not isinstance(taken, dict):
                return None
            return taken.pop(key, None)

    def drop_queued_updates(self, predicate=None):
        """Remove and return queued keys matching `predicate` (all if None).

        A queue this empties came empty without a release: the drain
        dropping a failed head's group-mates, a pin taking its key off.
        The last release saw them still queued and left a waiting
        cleanup (C1) to the next one, which may never come — so this
        kicks it, once the queue's lock is given back (`kick` reads the
        queue). C1, second review, measured.
        """
        with self._update_queue_lock:
            keep, taken = [], []
            for k in self._update_queue:
                (taken if (predicate is None or predicate(k)) else keep).append(k)
            self._update_queue = keep
            for k in taken:
                self._queued_at.pop(k, None)
        if taken and not keep:
            _kick_waiting_cleanup(self)
        return taken

    def queued_updates(self):
        """A snapshot of the queue as [(key, waiting_seconds), …], in order.

        A copy, deliberately: callers render it while the poll loop can
        be draining, and handing out the live list would let it change
        underneath a half-built message.
        """
        now = time.time()
        with self._update_queue_lock:
            return [(k, max(0.0, now - self._queued_at.get(k, now)))
                    for k in self._update_queue]

    def queued_waiting_seconds(self, key):
        """How long `key` has been queued, or None if it is not."""
        with self._update_queue_lock:
            if key not in self._update_queue:
                return None
            return max(0.0, time.time() - self._queued_at.get(key, time.time()))

    def has_queued_updates(self, host=None):
        with self._update_queue_lock:
            if host is None:
                return bool(self._update_queue)
            return any(_host_of_key(k) == host for k in self._update_queue)

    def mark_updating(self, key, version=""):
        """Note that `key` is being updated right now, to `version`.

        `version` is best-effort: it comes from the pending entry's
        `new_version`, which only exists when the remote image carries an
        OCI version label. An empty string is a normal answer and the
        callers render "updating" without a target rather than inventing
        one.
        """
        with self._update_queue_lock:
            self._updating[key] = version or ""
        # A cleanup waiting for the updates watches what they touched (C1).
        if getattr(self, "_queued_cleanup", None) is not None:
            import cleanup_queue
            cleanup_queue.touch(self, key)

    def clear_updating(self, key):
        """Forget `key` — the update finished, failed or was rolled back."""
        with self._update_queue_lock:
            self._updating.pop(key, None)

    @property
    def updating(self):
        """`{host key: target version}` for what is being updated now.

        A copy, so a caller iterating it cannot trip over the update
        thread finishing underneath it.
        """
        with self._update_queue_lock:
            return dict(self._updating)

    # ── What runs where, for an answer that queues (UX6) ──────────────
    def job_on(self, host):
        """`(key, num, total)` of the batch updating on `host` right now
        — the container it is at, its place in the batch and the batch's
        size — or None when no batch runs there (a cleanup, the scheduled
        self-update, a host claimed whose batch has not begun)."""
        lock = getattr(self, "_update_queue_lock", None)
        if lock is None:
            return None
        with lock:
            return (getattr(self, "_jobs", None) or {}).get(host)

    def job_words(self, host, t):
        """What is being updated on `host` right now, in `t`'s words, or
        None (UX6): "Running now · `local`: `web`, 1/6, then 5 more."

        The answer a request gets when it queues used to name the
        container being updated and a place: "position 1" behind the
        first of six read as "next" (my live test, 22.11.2026). This is
        the batch's progress and what is left of it, so the place can
        say it comes after that. A drained entry runs as a batch of one,
        so the drain's job is the entry it runs; what waits after it is
        on the queue and counted in the place. The host is named once
        more than one is managed, in the form UX2's headings use."""
        job = self.job_on(host)
        if not job:
            return None
        from container_store import split_host_key
        from live_status import where
        key, num, total = job
        h, name = split_host_key(key)
        kw = {"where": where(h) if _engine_multi(self) else "",
              "name": f"`{name}`"}
        if total <= 1:
            return t("queue_job_one", **kw)
        if num >= total:
            return t("queue_job_last", num=num, total=total, **kw)
        return t("queue_job", num=num, total=total, rest=total - num, **kw)

    def offer_status(self, host, *, status, lines, done):
        """Hand a batch's open status message to the drain of `host`
        (UX6), when entries wait on `host`'s queue. True when it was
        offered: the batch then leaves its closing line to whoever takes
        it — the drainer `kick_drain` starts for `host` with it, or the
        batch itself (`take_status_back`) when none started. Nothing
        waiting, it is not offered and the batch closes before it gives
        the lock back, as it did: what the release hands on (a queued
        self-update says it starts) comes after the result.

        `lines` are the batch's result lines, `done` how many containers
        it had. Never raises."""
        lock = getattr(self, "_update_queue_lock", None)
        if lock is None:
            return False
        try:
            with lock:
                if not any(_host_of_key(k) == host
                           for k in (getattr(self, "_update_queue", None)
                                     or ())):
                    return False
                offers = getattr(self, "_status_offers", None)
                if offers is None:
                    offers = self._status_offers = {}
                offers[host] = _Offer(status, list(lines), done)
            return True
        except Exception as e:                              # noqa: BLE001
            print(f"Could not hand the update status on: {clip(e)}")
            return False

    def take_status_back(self, host):
        """True when the status offered for `host` is still there: no
        drainer took it (the release kicked none — a stop, a pass holding
        the drain, the host busy again), and the caller closes it."""
        lock = getattr(self, "_update_queue_lock", None)
        if lock is None:
            return True
        with lock:
            return (getattr(self, "_status_offers", None) or {}).pop(
                host, None) is not None

    def _store_for(self, host):
        """Container state scoped to `host` (a `ManagedHost`, a host name,
        or None for the local one). See `host_store` for why single-host
        installs deliberately get the raw store back."""
        return host_store(self, host)

    @property
    def update_running(self):
        """True while any update flow holds the lock — on any host, since
        P1. Read-only view kept for the /check race-guard and any
        external callers.

        Only looks. It used to take the lock and give it straight back,
        and a real claim landing between those two calls was refused
        although nobody was updating."""
        return self._update_lock.locked()

    # ── The one door to the update lock ────────────────────────────────
    def claim_update(self, *, keys=None, hosts=None):
        """Take the update lock, or return False. Never waits.

        Since P1 the lock is one per host (`HostLocks`). `keys` (container
        keys) or `hosts` name the hosts to take — all of them or none —
        and an update on one host no longer waits for another's. Naming
        nothing takes the whole lock, every host, as every claim did
        before. What is released must name the same hosts
        (`release_update`).

        Everything that changes containers goes through this one lock:
        the scheduler's unattended batch, a single tap, "Update all", a
        confirmed major, a cleanup, the scheduled self-update. Before the
        lock reached all of them, a cron tick could recreate the very
        container somebody was mid-updating from a chat (v1.23.1).

        Never waiting is the rule, not an optimisation: a flow that
        blocked here would sit on a cron thread for as long as somebody's
        update takes, and every caller has something better to do with a
        "no" — queue the tap, skip the tick, say "busy". What they say
        stays with them.

        While this process is being stopped (`selfupdate.stopping`) the
        answer is always no: nothing may start an update in the shutdown
        (third review of the self-update edge cases).
        """
        if _being_stopped():
            return False
        names = _claim_host_names(keys, hosts)
        lock = self._update_lock
        if names is None or not hasattr(lock, "try_hosts"):
            # Whole: the self-update check, a cleanup, the scheduled
            # pass — or an engine a test built on a plain lock, where
            # every claim is the whole lock as it was before P1.
            return lock.acquire(blocking=False)
        # A self-update waits for every host to be free and then takes
        # them all (my decision of 19.11.2026). While it waits behind a
        # host that is still busy, no other host is claimed: with two
        # hosts taking turns it would never find them all free.
        if getattr(self, "_queued_selfupdate", None) and lock.locked():
            return False
        return lock.try_hosts(names)

    def claim_update_behind_prune(self, walk=None):
        """`claim_update` for the batch a scheduled pass put back: a
        cleanup's prune that holds the lock is waited for, anything else
        is not. `walk` is the pass's walk over its hosts; its `waited`
        is the seconds it has waited here so far, and what this claim
        waits is added to it.

        A prune holds every host for as long as `docker image prune`
        takes, and a pass that began meanwhile lost each host's batch to
        it until the next cron match, usually a day later (measured with
        a prune stood still: two of two batches). `hold_drain` cannot
        help, the prune already has the lock. So this one claim waits:
        `PRUNE_WAIT_MAX` seconds for the whole pass, counted in what was
        slept and carried in `walk.waited` from host to host, a look
        every `PRUNE_WAIT_POLL`. The rule that a claim never waits stays for
        everybody else, and for this one whenever the holder is not a
        prune: an update somebody started, a drainer, a self-update can
        take as long as a pull does.

        The prune holds ALL hosts of the cleanup under one claim, and a
        host's prune is given up to 180 s; the backup of the local
        images before it can outlast `PRUNE_WAIT_MAX`. A batch that
        waited that long is skipped like any other that finds the lock
        held, and tried again at the next cron match.

        `_pruning` is set under the whole lock and cleared by the release
        (`_prune_over`) just before the lock is free, so one more look
        follows a turn that still saw it: otherwise a look between those
        two lines would give up on a lock that is free a moment later.
        Not while this process is being stopped.
        """
        waited = getattr(walk, "waited", 0.0)
        seen = False
        while True:
            pruning = bool(getattr(self, "_pruning", False))
            if self.claim_update():
                return True
            if (not (pruning or seen) or _being_stopped()
                    or waited >= PRUNE_WAIT_MAX):
                return False
            seen = pruning
            step = min(PRUNE_WAIT_POLL, PRUNE_WAIT_MAX - waited)
            _wait(step, self)
            waited += step
            if walk is not None:
                walk.waited = waited

    def host_busy(self, name):
        """True while `name` is held — on its own, or with everything.
        Only looks, like `update_claimed`."""
        return _host_busy(self, name)

    def hosts_busy(self, targets):
        """True while a check or an update that names `targets` would run
        into a claim. `targets` as a command's `aim.targets` carries them:
        the `ManagedHost`s it covers, or None on a single-host install.
        None asks the whole lock, as every read of this kind did before
        the lock knew its hosts; a list is busy when any host in it is
        held, so a check over every host still waits for any claim and
        a check of one host does not wait for another's, unless a
        self-update is queued: it waits for every host. Only looks."""
        if targets is None:
            return self.update_running
        # A queued self-update waits for every host and `claim_update`
        # refuses all of them meanwhile; a look that said "free" here
        # would start a check and then queue its update.
        lock = self._update_lock
        if (getattr(self, "_queued_selfupdate", None)
                and hasattr(lock, "locked") and lock.locked()):
            return True
        return any(_host_busy(self, h) for h in targets)

    @property
    def update_claimed(self):
        """True while somebody holds the update lock. Only looks.

        For a caller that just wants to say "busy" before trying — the
        Web page's banner. The answer can be stale the moment it is
        returned; the claim that decides is still `claim_update`.
        """
        return self._update_lock.locked()

    def release_update(self, *, after=None, kick=True, keys=None,
                       hosts=None):
        """Give the update lock back, then run `after` — when none is
        given, the engine's own hand-over of a queued self-update
        (`_hand_on_selfupdate`).

        `keys` / `hosts` name the hosts the claim took (`claim_update`);
        naming nothing gives back the whole lock.

        Kept held while the self-update's helper is swapping the
        container: this process is about to be stopped and nothing may
        start an update in its last seconds.

        Nothing in here may raise before or instead of the release. The
        swap flag is read defensively because a bare read once raised
        inside a `finally` — `_swap_in_flight` had been orphaned out of
        `__init__` by an unrelated edit, the lock stayed held for the life
        of the process, and every later update queued behind a batch that
        had finished 40 minutes earlier. A release of a lock nobody holds
        is a bug somewhere else; it goes to the log instead of raising out
        of the caller's `finally` over whatever it was about to report.

        `after` runs outside any handler here, so when the release happens
        in an exception unwind it still sees `sys.exc_info()`.
        `selfupdate.run_queued` needs that: after a crashed batch it
        cancels the queued self-update instead of restarting on top of it.

        Then the queue (Q13): whatever was queued while this was held is
        worked off by the engine's drainers (one per host at most since
        P1), whoever released and on every install. After `after`, so when a self-update and
        containers both waited, the self-update goes first — the order
        it always had (my decision of 18.11.2026). `after` goes along to
        the drainer, whose own releases hand it on in turn. Those pass
        `kick=False`: the drain is already working the queue, and its
        next turn takes whatever came in.

        While this process is being stopped (`selfupdate.stopping`, set
        first thing by main.py's SIGTERM handler) the lock is kept too,
        whoever releases: the drainer is not kicked, and whatever is queued
        is named with the stop and dropped — it goes with the process.
        `after` still runs: a self-update queued behind this one then hears
        that it does not happen, because `selfupdate.start` says no in a
        shutdown. Until the third review of the self-update edge
        cases only the swap flag was asked here, and a stop during the
        automatic self-update's pull of its own image gave the lock back
        and kicked the drainer: a queued `web @nas` ran in the shutdown
        (measured on 73505a7). The same for any release — a tap that ended
        during the stop handed its queue on just the same.
        """
        try:
            swap = bool(getattr(self, "_swap_in_flight", False))
        except Exception:
            swap = False
        # What the claim ran there is over (UX6).
        _forget_jobs(self, _claim_host_names(keys, hosts))
        _forget_batches(self, _claim_host_names(keys, hosts))
        _prune_over(self)
        if after is None:
            # A self-update queued behind this claim starts from here
            # even when the caller hands nothing on (F4, A02). Measured
            # on a5b226e: the automatic self-update check releases
            # without `after`, and a /selfupdate asked during its pull
            # stayed queued with the lock free — and a /cleanup asked
            # with it waited behind that self-update with no end.
            after = getattr(self, "_hand_on_selfupdate", None)
        if _being_stopped():
            if not swap:
                print("release_update: this process is being stopped — "
                      "keeping the update lock")
            try:
                if after is not None:
                    after()
            finally:
                self.drop_queue_for_swap("update_queue_dropped_stopping")
            return
        if not swap:
            names = _claim_host_names(keys, hosts)
            try:
                if names is None or not hasattr(self._update_lock,
                                                "release_hosts"):
                    self._update_lock.release()
                else:
                    self._update_lock.release_hosts(names)
            except RuntimeError:
                print("release_update: the update lock was not held "
                      "— nothing to give back")
        try:
            if after is not None:
                after()
        finally:
            if kick:
                self.kick_drain(after=after)
            # A cleanup that waited for this one goes once nothing else
            # does (C1). After the drainer's kick, so a queued update
            # still goes first.
            _kick_waiting_cleanup(self)

    @contextlib.contextmanager
    def update_claim(self, after=None, *, keys=None, hosts=None):
        """`claim_update` / `release_update` as a `with` block.

        Yields whether the lock was claimed. Only a claim that won is
        released (and only then does `after` run); a crash inside gives
        the lock back and goes on.
        """
        claimed = self.claim_update(keys=keys, hosts=hosts)
        try:
            yield claimed
        finally:
            if claimed:
                self.release_update(after=after, keys=keys, hosts=hosts)

    def drop_queue_for_swap(self, key="update_queue_dropped_selfupdate"):
        """Take everything off the queue and name it, to every channel,
        once the self-update's helper has started (Q16h; after the start,
        not before it, since Q16i).

        The helper stops this process within seconds, and the queue lives
        in memory: whatever was on it went with the restart, and nobody
        was told. Measured on f6824c8: a tap
        held the lock, Discord and the Web UI queued `web @nas` and `db`,
        `/selfupdate` queued behind them; the tap's release started the
        self-update inside its `after`, and the helper launched with both
        still queued. The drain never got to say anything, because the
        release runs `after` before it kicks the drainer, and a held
        scheduled pass keeps the kick back anyway. So the swap says it
        itself, whoever started it. `selfupdate.swap` raises
        `_swap_in_flight` before the helper's launch, so nothing new is
        queued from then on (the queue refuses under its own lock), and
        calls this only once the launch succeeded: a helper that failed
        had already cost the queue, named "did not run" for a swap that
        never happened (Q16i, measured on 2ddd2a0). The pending entries
        stay; the restarted process finds them in the list.

        `key` names them differently when the self-update is off because
        this process is being stopped (`update_queue_dropped_stopping`,
        review of 3999b85): no restart is coming then.

        Returns the keys it took off. Never raises: a sentence that fails
        must not stop the self-update it is about.
        """
        # A waiting cleanup goes with the process just the same (C1).
        import cleanup_queue
        cleanup_queue.drop(self, "cleanup_queue_dropped_stopping"
                           if key == "update_queue_dropped_stopping"
                           else "cleanup_queue_dropped_selfupdate")
        try:
            left = self.drop_queued_updates()
        except Exception as e:                              # noqa: BLE001
            print(f"Queue drop before the self-update failed: {clip(e)}")
            return []
        if left:
            try:
                self._say_drain(key, {"keys": left})
            except Exception as e:                          # noqa: BLE001
                print(f"Could not name the queue the self-update drops: "
                      f"{clip(e)}")
        return left

    # ── Claim, or say why not and queue ────────────────────────────────
    def claim_or_queue(self, container_key):
        """Claim the update lock for one container, or queue it.

        `(True, None, {})` when the lock was free: the caller now holds
        it and gives it back with `release_update`. Otherwise `(False,
        key, params)`, with the lock untouched and `key` what to tell
        the person:

          update_same_running    `container_key` is the one being
                                 updated right now — not a second job
          update_queue_full      {max}: it did not fit
          update_already_queued  {since_seconds}: it was on the queue
          update_queued          {pos}: it is on the queue now
          update_not_queued_pinned    {}: pinned, kept off the queue
                                 (and taken off it, if it was waiting)
          update_not_queued_excluded  {}: excluded from updates, the same
          update_refused_pin_list     {}: the pin list cannot be read
                                 (`held_back`, Q16f)
          update_refused_selfupdate   {}: Docksentry is swapping itself
                                 for a new image, nothing is queued (Q16h)
          update_refused_stopping     {}: Docksentry is being stopped,
                                 nothing is queued (fifth review of the
                                 self-update edge cases)

        (`update_batch_running` is only `claim_or_queue_many`'s: a
        request for the keys of a batch that runs.)

        A key and its parameters, never a sentence: every connection
        adds the container's name and says it in its own words, and
        `since_seconds` stays raw so each renders it as it likes.
        """
        if self.claim_update(keys=[container_key]):
            return True, None, {}
        # A self-update's swap (Q16h) is refused by the queue itself,
        # under its own lock (`enqueue_update`, -2): a look here first
        # left a window to the drop (Q16i).
        # Tapping the SAME container again while it is running is not a
        # second piece of work — it is the same one. Queueing it meant
        # the drain picked it up after the update had finished and
        # emptied the pending list, and then reported "container not in
        # update list" directly under a green OK (seen on my local
        # instance, 08.10.2026).
        if container_key in self.updating:
            return (False,) + self._queue_answer(container_key, None)
        # A pinned or excluded container does not go on the queue (Q16f):
        # the drainer would have updated it later, past the pin.
        why = self.held_back(container_key)
        if why is not None:
            self._unqueue_held({container_key: why})
            return (False,) + self._held_answer(why)
        pos = self.enqueue_update(container_key)
        if pos > 0:
            _kick_free_hosts(self)
        return (False,) + self._queue_answer(container_key, pos)

    def claim_or_queue_many(self, keys):
        """`claim_or_queue` for one request that names several containers.

        ONE claim for the whole request: `(True, [])` when every host it
        names was free (P1: those hosts, not the others), and the caller
        runs every key under it and releases with the same keys — a batch
        never queues behind itself. One busy host queues the whole
        request; the entries of hosts that are free start at once, each
        host's on its own drainer. Otherwise `(False, outcomes)`, one
        `(key, i18n key, params)` per distinct key in the order asked,
        with the same keys as `claim_or_queue`. The new keys go on the
        queue all together or not at all (`enqueue_updates`); when they
        do not fit, the request is answered as a whole: every key of it
        gets `update_queue_full`, the running one and one already
        waiting too (that one keeps its place on the queue). With
        nothing new to place, each key is answered for itself. A pinned
        or excluded key is not placed and gets its own answer (Q16f), and
        one already waiting is taken off, unless the request did not fit;
        an unreadable pin list refuses the whole request, every key with
        `update_refused_pin_list`. During a self-update's swap the queue
        refuses every new key (-2), answered `update_refused_selfupdate`
        (Q16h; by the queue under its own lock since Q16i); in a stop it
        refuses every new key (-3), answered `update_refused_stopping`.

        A request for exactly the keys of a batch of two or more that
        runs (`_batch_keys`) is answered once, `update_batch_running`
        for every key, and nothing is queued — outside a swap and a
        stop, where the two refusals above are the truer answer.
        """
        if self.claim_update(keys=keys):
            _note_batch(self, list(dict.fromkeys(keys)))
            return True, []
        keys = list(dict.fromkeys(keys))
        running = self.updating
        # The same keys as a batch that is running: one answer for the
        # batch, nothing queued behind it. Not in a swap or a stop: there
        # the queue's own refusal is the truer answer, the rest of the
        # batch goes with the process.
        if (not getattr(self, "_swap_in_flight", False)
                and not _being_stopped() and _in_running_batch(self, keys)):
            return False, [(k, "update_batch_running", {}) for k in keys]
        # Pinned and excluded keys stay off the queue and are answered
        # for themselves (Q16f); the rest goes on as before. One pin read
        # per host for the whole request.
        pins, held = {}, {}
        for k in keys:
            why = None if k in running else self.held_back(k, pins=pins)
            if why is not None:
                held[k] = why
        if "pin_list_unreadable" in held.values():
            # Nobody can tell what is pinned: the request as a whole is
            # refused, as every connection refuses it before claiming.
            return False, [(k,) + self._held_answer("pin_list_unreadable")
                           for k in keys]
        # Onto the queue in the order the batch would have run them: the
        # drainer runs one key per run, so the batch's group sort never
        # sees two of them. Without this, the same Web bulk ran a group's
        # dependent before its head whenever the lock happened to be busy
        # (measured in T5 on 2354a6b: db,web of the group [web, db] ran
        # web → db on a free lock, db → web queued). The answers stay in
        # the order asked.
        positions = self.enqueue_updates(self._in_group_order(
            [k for k in keys if k not in running and k not in held]))
        # My decision for batches (18.11.2026): a batch that does not
        # fit is answered as a whole with "queue full". Telling one key
        # of it "already queued" next to "queue full" for the rest reads
        # as if part of the request had gone through.
        if -1 in positions.values():
            return False, [(k,) + self._queue_answer(k, -1) for k in keys]
        self._unqueue_held(held)
        if any(p > 0 for p in positions.values()):
            _kick_free_hosts(self)
        return False, [
            (k,) + (self._held_answer(held[k]) if k in held
                    else self._queue_answer(
                        k, None if k in running else positions[k]))
            for k in keys]

    def held_back(self, key, *, labels=False, pins=None, checker=None):
        """Why the container behind `key` must not be updated now, or None.

          pin_list_unreadable  its host's pin list cannot be read, so
                               every container counts as pinned
          pinned               pinned (`/pin`, the Web UI)
          pinned_label         only with `labels`: a `docksentry.pin`
                               label. Told apart because a label is not
                               read when a key is queued, so it may have
                               been there before the tap, and "pinned
                               while it waited" would be false
          excluded             `EXCLUDE_CONTAINERS`, or, with `labels`,
                               `docksentry.exclude` / `docksentry.enable=false`

        The same rules and the same reads `get_running_containers` uses
        to leave a container out of a check (`_get_pinned`, `name_matches`,
        `label_bool`), on the checker of the key's host. A pending entry
        passed them when it was found, but a pin set since then never
        reached the queue: a queued update ran past it (Q16f, measured on
        ffbafc5 for the tap, "Update all", Discord and the Web UI).

        `labels` asks the host for the container's labels, one `inspect`.
        Only what is about to update the container asks that, right
        before it would: the drain, and the batch every manual update
        runs through (Q16g). Putting a key on the queue asks no host
        while another update runs (Q16). A label changes only with a
        recreate. A label read that fails reads as no labels, as in a
        check. `pins` is a dict to keep one pin read per checker across
        several keys. `checker` is the one that will do the update, when
        the caller has it already; otherwise the key's host's. A key
        whose host this engine does not know answers None: `run_keys`
        refuses it on its own.
        """
        from container_store import split_host_key
        from update_checker import (EVERYTHING_PINNED, UpdateChecker,
                                    name_matches)
        if checker is None:
            checker = self._checker_for_key(key)
        if checker is None:
            return None
        name = split_host_key(key)[1]
        read = getattr(checker, "_get_pinned", None)
        if callable(read):
            if pins is None:
                pins = {}
            if id(checker) not in pins:
                pins[id(checker)] = read()
            pinned = pins[id(checker)]
            if pinned is EVERYTHING_PINNED:
                return "pin_list_unreadable"
            if name in pinned:
                return "pinned"
        cfg = getattr(checker, "config", None) or self.config
        if name_matches(name, getattr(cfg, "exclude_containers", None) or []):
            return "excluded"
        if labels:
            get = getattr(checker, "get_container_labels", None)
            lab = get(name) if callable(get) else {}
            flag = UpdateChecker.label_bool
            if flag(lab, "pin") is True:
                return "pinned_label"
            if flag(lab, "enable") is False or flag(lab, "exclude") is True:
                return "excluded"
        return None

    def _held_now(self, key, checker, *, labels):
        """`held_back` for `run_keys`, before anything is marked or said
        (UX8). A read that raises answers None: the key goes on as it did
        before this question, and the batch asks its own right before the
        update."""
        if checker is None:
            return None
        try:
            return self.held_back(key, labels=labels, checker=checker)
        except Exception as e:                              # noqa: BLE001
            print(f"Pin check for {key} failed: {clip(e)}")
            return None

    def _unqueue_held(self, held):
        """Take the keys `held_back` just held off the queue, if one of
        them was already waiting there.

        `held` is `{key: why}`. The answer for such a key says "not
        queued", so it must not stay on the queue: a container tapped,
        then pinned, then tapped again was still waiting, and unpinning
        it let the drain update it with nobody asking again (measured on
        8556e4f). An unreadable pin list is left alone: its answer says
        nothing was started, not that the entry is gone, and the drain
        refuses the entry while the list stays unreadable.
        """
        drop = {k for k, why in held.items()
                if why in ("pinned", "excluded")}
        if drop:
            self.drop_queued_updates(lambda k: k in drop)

    @staticmethod
    def _held_answer(why):
        """`(i18n key, params)` for a key `held_back` kept off the queue."""
        if why == "pin_list_unreadable":
            return "update_refused_pin_list", {}
        if why == "pinned":
            return "update_not_queued_pinned", {}
        return "update_not_queued_excluded", {}

    def _in_group_order(self, keys):
        """`keys` in the order they go on the queue: hosts as they first
        come up (the Web worker splits a selection the same way), and on
        each host the group members by group and place before everything
        else, as `_process_update_batch` sorts them. The rest keeps the
        order it came in, which is the selection. That is not quite what
        a free lock does: there the worker takes a host's containers in
        pending-file order, so containers in no group run in the order
        the pending file lists them, and the two match only when the
        selection does too. Groups and hosts match. A host whose groups cannot
        be read keeps its keys as they are — the order is a courtesy,
        not a reason to refuse the request."""
        from container_store import split_host_key
        hosts, by_host = [], {}
        for k in keys:
            h = split_host_key(k)[0]
            if h not in by_host:
                by_host[h] = []
                hosts.append(h)
            by_host[h].append(k)
        out = []
        for h in hosts:
            mine = by_host[h]
            try:
                groups = host_store(self, h).get_groups() or {}
            except Exception:                               # noqa: BLE001
                out.extend(mine)
                continue
            position = {}
            for gid, g in groups.items():
                for pos, cname in enumerate(g.get("containers") or []):
                    position[cname] = (gid, pos)

            def _rank(k):
                gp = position.get(split_host_key(k)[1])
                return (0,) + gp if gp else (1, "", 0)
            out.extend(sorted(mine, key=_rank))
        return out

    def _queue_answer(self, container_key, pos):
        """`(i18n key, params)` for a claim that lost. `pos` is what the
        queue said (`enqueue_update`), or None for the container that is
        being updated right now."""
        if pos is None:
            return "update_same_running", {}
        if pos == -1:
            return "update_queue_full", {"max": self.UPDATE_QUEUE_MAX}
        if pos == -2:
            # The swap began after the caller's own look (Q16i).
            return "update_refused_selfupdate", {}
        if pos == -3:
            # This process is being stopped: a queue would go with it.
            return "update_refused_stopping", {}
        if pos == 0:
            # How long it has been sitting there, because "already in
            # the queue" alone reads as "you already pressed this" — and
            # the entry may have been stranded since another day (see
            # the Telegram sweep). A genuine double tap says "for 2s",
            # which is also the truth.
            waited = self.queued_waiting_seconds(container_key)
            return "update_already_queued", {
                "since_seconds": waited if waited is not None else 0}
        return "update_queued", {"pos": pos}

    # ── Working the queue off ───────────────────────────────────────────
    def drain_queue(self, run_one, *, group_of, say, last_group=None,
                    after=None, host=None):
        """Run whatever was queued while an update held the lock.

        `host` is the host whose entries this drain works off, claiming
        that host and no other (P1); None takes, each turn, the host of
        the entry at the head of the queue.

        `run_one(key)` updates one container and returns the group a
        failure of it takes down, or None. It runs under the drain's
        claim and must not give the lock back: the drain claims before
        it takes an entry, holds the claim through `run_one` and
        releases it after, handing `after` to `release_update` — one
        claim and one release per entry, and the drain is the only one
        that releases. `group_of(key)` names a key's group.
        `say(key, params)` tells the person; `params` carry raw container
        keys under "keys", each connection names them its own way:

          update_queue_dropped_selfupdate  {keys}: not run, a self-update
                                           restarts the process first
          update_queue_skipped_group       {group, keys}: group-mates of
                                           the failure, taken off
          entry_failed                     {key, error}: `run_one` raised.
                                           Not an i18n key — Telegram
                                           says the error raw.

        `last_group` is the group of the run that came before the drain.
        `after` is what every release hands on (a queued self-update), as
        it did when each run released for itself. Those releases do not
        kick the drainer (`kick=False`): this loop is the drain, and its
        next turn sees whatever was queued meanwhile.

        Since Q13 the one caller is the engine's drainer
        (`kick_drain` → `_drain_on_thread`), with the engine's own
        `_drain_one`, `_group_of_key` and `_say_drain`. Called anywhere
        else it would be a second drainer next to that one.

        Never raises because of `run_one`: a queue is a convenience and
        must not be able to take down the update that finished
        successfully before it.
        """
        handed_on = False
        while True:
            # A self-update waiting with the lock free was queued behind a
            # release that handed nothing on (`check_selfupdate_auto`
            # passes no `after`). Nobody else is going to start it, so the
            # drain does, through a claim and a release of its own, before
            # it looks at the queue: up to date it comes back and the
            # queue runs, a restart is named below. Once only — a hand-over
            # that leaves it waiting (no context to start it from) falls
            # through to the queue, which runs: the drop below says
            # "restarts" only where a swap is under way or this process is
            # being stopped (C8). Without this hand-over the queue was
            # dropped "because a self-update restarts first" and that
            # self-update stayed queued (Q13 review, measured).
            if (self._queued_selfupdate
                    and not getattr(self, "_swap_in_flight", False)):
                if not handed_on:
                    handed_on = True
                    if self.claim_update():
                        self.release_update(after=after, kick=False)
                        continue
                # Another host still updating (P1) is no reason to do
                # anything here: the self-update waits for it and then
                # takes every host, and `claim_update` below refuses this
                # queue's next entry while it waits, so the queue stays as
                # it is; that host's release starts the self-update and
                # kicks the drainers again. Until C8 a waiting self-update
                # dropped the queue as "restarts now", and a check here
                # (`update_claimed`) held that back; the drop is gone, the
                # claim refusal is the one rule (measured with the
                # parallel-hosts procedure on both).
            if self._drop_for_selfupdate(say):
                return
            # A failed container takes its group-mates with it: the group
            # order exists because they depend on each other, and updating
            # the next one against a head that just failed is how you get
            # an app talking to a database that rolled back. Same rule the
            # automatic batch already follows.
            if last_group:
                self.drop_group_mates(last_group, group_of=group_of, say=say)
                last_group = None
            mine = host
            if mine is None:
                heads = self.queued_hosts()
                mine = heads[0] if heads else LOCAL_HOST
            if not self.has_queued_updates(mine):
                return
            # Claimed per entry rather than held across the whole queue,
            # so the scheduler and a queued self-update can still get in
            # between two entries — but not halfway through one. It used
            # to be taken and given straight back here, with `run_one`
            # claiming it again; anybody landing in that moment sent the
            # entry to the back of the queue with a second "queued at
            # position N" (Q10, measured in test_update_queue).
            # Only this host's (P1): the other hosts work theirs off.
            if not self.claim_update(hosts=[mine]):
                # Something else holds it. Nothing was taken, so the entry
                # keeps its place at the head; whoever holds the lock now,
                # or the next sweep, works the queue off.
                return
            key = self.take_queued_update(host=mine)
            if key is None:
                # Emptied between the look and the claim.
                self.release_update(after=after, kick=False, hosts=[mine])
                return
            try:
                last_group = run_one(key)
            except BaseException as e:
                # Given back inside the handler, so `after` still sees the
                # crash: `selfupdate.run_queued` cancels a queued
                # self-update after one rather than restart on top of it.
                self.release_update(after=after, kick=False, hosts=[mine])
                if not isinstance(e, Exception):
                    raise
                say("entry_failed", {"key": key, "error": str(e)})
                last_group = None
                continue
            # Given back before anything is said: a `say` that raised
            # while the drain still held the claim kept the update lock
            # for the life of the process. A self-update queued during
            # this entry runs from this release, through `after`, and the
            # top of the loop then sees whether it is restarting.
            self.release_update(after=after, kick=False, hosts=[mine])

    def _drop_for_selfupdate(self, say):
        """True when a swap is under way, after taking the queue off and
        naming what was on it; and, without dropping anything, when a
        self-update is waiting while this process is being stopped.

        A self-update restarts the process, which would take the rest of
        the queue with it. Stop and NAME what is not going to run —
        dropping work quietly is the bug this whole change exists to fix,
        and doing it here would be worse than never having queued at all.
        Only while it is a fact, though: a self-update that merely waits
        (queued, not yet run, or one that came back without a restart)
        dropped the queue for a restart that did not come (C8, measured
        with the windows forced).

        A swap under way (`_swap_in_flight`: the helper is launched and
        this process is about to be stopped) counts too, because that is
        the one moment "about to restart" is a fact. A self-update queued
        during an entry is only known to restart once it has run: up to
        date, or a failed pull, comes back without one, and then the rest
        of the queue runs. Named before it started, the rest was dropped
        for nothing under "about to restart" (Q10 review, measured).
        On a real restart the drain usually never gets back here: the
        helper's stop lands inside `swap`'s 30-second wait. Since Q16h the
        swap names and drops the queue itself before the helper starts
        (`drop_queue_for_swap`), so by then there is nothing left here.
        The entries stay in the pending list either way.
        """
        try:
            swapping = bool(getattr(self, "_swap_in_flight", False))
        except Exception:
            swapping = False
        if not swapping:
            # A self-update that only waits restarts nothing yet: the
            # entries run (every release hands it on anyway, and a
            # restart that does come names what is left). A process that
            # is being stopped ends the drain without dropping: the
            # release in the stop names the queue.
            return bool(self._queued_selfupdate) and _being_stopped()
        left = self.drop_queued_updates()
        if left:
            say("update_queue_dropped_selfupdate", {"keys": left})
        return True

    def drop_group_mates(self, group, *, group_of=None, say=None):
        """Take `group`'s members off the queue and say which.

        A failed container takes its queued group-mates with it (see
        `drain_queue`). The drain does it before its next entry; a
        single update that failed does it itself before it lets go of
        the lock, so the drainer that release starts finds them gone.
        `group_of` and `say` default to the engine's own. Returns the
        keys it dropped.
        """
        group_of = group_of or self._group_of_key
        say = say or self._say_drain
        mates = self.drop_queued_updates(lambda k: group_of(k) == group)
        if mates:
            say("update_queue_skipped_group", {"group": group, "keys": mates})
        return mates

    # ── The one drainer (Q13) ───────────────────────────────────────────
    @property
    def _drainer(self):
        """One of the running drainers, or None when none runs."""
        lock = getattr(self, "_update_queue_lock", None)
        with (lock if lock is not None else contextlib.nullcontext()):
            for t in (getattr(self, "_drainers", None) or {}).values():
                return t
        return None

    def kick_drain(self, after=None, hosts=None):
        """Work the queue off on a thread of its own, unless one already is.

        One drainer per host since P1, each claiming only its own host
        (`drain_queue(host=…)`): an entry for `web @nas` no longer waits
        behind the local queue. `hosts` limits the kick to those hosts;
        None is every host with something queued.

        Every release of the lock ends here (`release_update`), and so
        do both sweeps, the Telegram poll loop's and the scheduler's
        (`sweep_queue(engine.kick_drain)`). Until Q13 the queue was
        worked off where a Telegram path happened to let go of the lock
        — the end of a single update, and the poll loop — so an install
        with Telegram switched off never ran a queued update at all.

        At most one drainer runs per host. Its slot is taken under the
        queue's own lock, so two releases at the same moment start one
        thread for a host, and a kick while it works starts nothing: the
        running one takes the new entry on its next turn. Its own releases do not kick
        (`kick=False`, see `drain_queue`). While a scheduled pass holds
        it back (`hold_drain`) a kick is kept, not started, and the end of
        the pass starts it.

        `after` is what each of the drainer's releases hands on, as the
        release that kicked it did (a front end's queued self-update);
        without one, the engine's own hand-over through the shared
        self-update context.

        Returns the thread it started, or None. Never raises: it runs
        from `release_update`, inside other flows' `finally`.

        While this process is being stopped nothing starts, whoever kicks
        (see `release_update`), and whatever is queued is named with the
        stop and dropped, as a release in the stop does. Until the fourth
        review of the self-update edge cases a kick in the stop just said
        None: a queue the stop found with the lock free — behind a
        scheduled pass that held the drainer when a tap ended — went with
        the process and nobody was told (measured on 2a41a6f). Not while a
        swap is under way: the swap names its queue itself, with the
        restart. Nothing new reaches the queue in a stop (`enqueue_update`,
        -3), so what this names was queued before the stop began.
        """
        if _being_stopped():
            if not getattr(self, "_swap_in_flight", False):
                try:
                    self.drop_queue_for_swap("update_queue_dropped_stopping")
                except Exception as e:                      # noqa: BLE001
                    print(f"Could not name the queue the stop drops: {e}")
            return None
        # An engine assembled by hand without a queue (most fixtures
        # build one with `__new__`) has nothing to work off.
        if not getattr(self, "_update_queue", None) or getattr(
                self, "_update_queue_lock", None) is None:
            return None
        try:
            with self._update_queue_lock:
                if getattr(self, "_drain_holds", 0):
                    # A scheduled pass is between two of its steps; the
                    # kick waits for its end (`hold_drain`).
                    self._held_kick = (after,)
                    return None
                drainers = getattr(self, "_drainers", None)
                if drainers is None:
                    drainers = self._drainers = {}
                first = None
                for h in dict.fromkeys(_host_of_key(k)
                                       for k in self._update_queue):
                    if h in drainers or (hosts is not None
                                         and h not in hosts):
                        continue
                    if (_host_busy(self, h)
                            and not getattr(self, "_swap_in_flight", False)):
                        # Somebody else holds that host; their release
                        # kicks again. A drainer started now would only
                        # lose its claim, and on its way out its sweep
                        # would start the next one for as long as that
                        # host stayed busy (P1). Not during a swap: then
                        # the drainer is the one that names what will not
                        # run (`_drop_for_selfupdate`).
                        continue
                    # A batch's status waiting for this host's drain
                    # goes along (UX6), taken here under the lock, so
                    # the batch knows after its release whether to close
                    # it itself (`take_status_back`).
                    offer = (getattr(self, "_status_offers", None)
                             or {}).pop(h, None)
                    t = threading.Thread(target=self._drain_on_thread,
                                         args=(after, h, offer),
                                         name="update-queue-drain",
                                         daemon=True)
                    # Started under the lock and only then put in the
                    # slot, so nobody reading the slot finds a thread that
                    # has not started. `start` only waits for the thread
                    # to exist; its first look at the queue waits for this
                    # lock, and so does its giving the slot back.
                    t.start()
                    drainers[h] = t
                    first = first or t
            return first
        except Exception as e:                              # noqa: BLE001
            print(f"Queue drain could not start: {e}")
            return None

    def hold_drain(self):
        """Keep the drainer back until `let_drain_go`, for one pass.

        The scheduler's pass is a row of claims: the automatic self-update
        check, `handle_autoupdates` once per host and the post-update
        cleanup each claim and release on their own.
        Every one of those releases kicks the drainer, and a queued update
        then took the lock in the gap between two hosts: the next host's
        batch failed its claim and was "skipped" until the next cron match,
        usually a day later (Q13 review, measured). The lock is free in
        that gap, the pass is not done.

        So for the length of a pass a kick is kept, not started; the last
        `let_drain_go` starts it. Counted, because the deferred check after
        a restart walks the hosts on a thread of its own and can overlap a
        pass. A drainer that was already running goes on as before — this
        only stops a new one. Never raises.
        """
        lock = getattr(self, "_update_queue_lock", None)
        if lock is None:
            return
        try:
            with lock:
                self._drain_holds = getattr(self, "_drain_holds", 0) + 1
                # Which thread holds: the pass's own cleanups run on it
                # (`_cleanup_must_wait`).
                self._drain_holders = (getattr(self, "_drain_holders", None)
                                       or []) + [threading.get_ident()]
        except Exception as e:                              # noqa: BLE001
            print(f"Queue drain hold failed: {e}")

    def let_drain_go(self):
        """End one `hold_drain`; the last one starts the kick it kept.

        Returns the drainer it started, or None. Never raises.
        """
        lock = getattr(self, "_update_queue_lock", None)
        if lock is None:
            return None
        try:
            with lock:
                holds = getattr(self, "_drain_holds", 0)
                self._drain_holds = holds - 1 if holds > 0 else 0
                holders = list(getattr(self, "_drain_holders", None) or [])
                me = threading.get_ident()
                if me in holders:
                    holders.remove(me)
                elif holders:
                    holders.pop(0)
                self._drain_holders = holders
                kept = getattr(self, "_held_kick", None)
                # While another hold is left, the kick stays kept. Without
                # this check `kick_drain` would keep it again (it looks at
                # the count itself), so no mutation of this line alone
                # shows; it saves the round trip.
                if self._drain_holds:
                    return None
                self._held_kick = None
        except Exception as e:                              # noqa: BLE001
            print(f"Queue drain hold failed: {e}")
            return None
        started = None
        if kept is not None:
            started = self.kick_drain(after=kept[0])
        # The hold kept a waiting cleanup's gate back as well
        # (`cleanup_queue.blocked`). No sweep follows the end of a hold:
        # the scheduled pass ends it on its worker thread and the
        # deferred check after a restart on its own, and neither sweeps.
        _kick_waiting_cleanup(self)
        return started

    def _drain_on_thread(self, after, host=None, offer=None):
        """The drainer's body: `drain_queue` with the engine's own hooks,
        for `host`'s entries (None: whichever stands at the head), in the
        status message a batch handed on (`offer`, UX6) or one of its own.

        On its way out it gives the slot back and sweeps once. A drain
        that lost its claim to somebody else leaves the entry for that
        somebody's release — and if that release came while this thread
        still held the slot, its kick started nothing.
        """
        finished = False
        # One status message for the whole run (UX1), closed when the
        # queue is worked off, before the slot is given back.
        sessions = getattr(_DRAIN, "by_engine", None)
        if sessions is None:
            sessions = _DRAIN.by_engine = {}
        session = sessions[id(self)] = _DrainStatus(self, host, offer)
        try:
            self.drain_queue(self._drain_one, group_of=self._group_of_key,
                             say=self._say_drain,
                             after=after or self._hand_on_selfupdate,
                             host=host)
            finished = True
        except Exception as e:                              # noqa: BLE001
            print(f"Queue drain failed: {clip(e)}")
        finally:
            sessions.pop(id(self), None)
            session.close()
            with self._update_queue_lock:
                (getattr(self, "_drainers", None) or {}).pop(host, None)
        # Not after a drain that raised: the same entry would raise again
        # on a new thread, as often as this could start one.
        if finished:
            self.sweep_queue(lambda: self.kick_drain(after=after))

    def _drain_one(self, key):
        """One queued entry, under the drain's claim: `drain_queue`'s
        `run_one`. Returns the group its failure takes down, or None.

        Said in the drain run's status message (`_DrainStatus`, UX1).
        Called outside a drainer (the tests do), the entry gets a status
        message of its own, closed when it is done.
        """
        session = (getattr(_DRAIN, "by_engine", None) or {}).get(id(self))
        if session is not None:
            return self._drain_entry(key, session)
        session = _DrainStatus(self, _host_of_key(key))
        try:
            return self._drain_entry(key, session)
        finally:
            session.close()

    def _drain_entry(self, key, session):
        """`_drain_one`'s body, saying what happens in `session`.

        What Telegram's single update did for a queued key, said through
        the broadcast seam instead of one chat: an unreadable pin list
        refuses it, `run_keys` runs it on its own host's checker, and
        the result is the batch's card for the plugins plus a line in
        Telegram's status message of the drain run (beside the running
        line, the cascade and "all done"). Whatever did not run is told
        to every channel — a queued update that quietly does nothing is
        the thing this queue exists to avoid. A container pinned or excluded
        since it was queued, or by a label, is not run (`held_back`,
        Q16f) and its pending entry stays.
        """
        seam = self._seam()
        since = self._taken_since(key)
        # Pinned or excluded while it waited (Q16f): it was queued before
        # the pin, or a label says so now. Off the queue already (the
        # drain took it), said to every channel, and the pending entry
        # stays where it is — the pin decides, not the queue. The pin
        # list is read once, here: an unreadable one refuses the entry.
        why = self.held_back(key, labels=True)
        if why == "pin_list_unreadable":
            # Named: two entries refused here were two identical nameless
            # lines (Q16i, measured on 2ddd2a0).
            seam.tell(self._t("update_queue_skipped_pin_list",
                              name=self._key_label(key)))
            return None
        if why is not None:
            seam.tell(self._t(f"update_queue_skipped_{why}",
                              name=self._key_label(key)))
            return None

        def starting(k, target):
            session.starting(k)

        def report(k, target, success, msg):
            session.result(_result_line(
                self, update_result.of_update(target, success, msg)))

        def done():
            session.all_done = True

        def unwritten(k, err, updated):
            # Once per drain run, to every channel, like the drain's
            # other sentences: the queue may come from any of them.
            said = getattr(session, "disk_said", None)
            if not isinstance(said, set):
                said = session.disk_said = set()
            if not unwritten_once(said, (self.config.pending_file,
                                         getattr(err, "errno", None)),
                                  updated):
                return
            seam.tell(pending_unwritten(
                self._t, self.config.pending_file, err, updated))

        results, _all_done = self.run_keys(
            [key], checker_for=self._checker_for_key,
            group_of=self._group_of_key,
            enrich=self._enrich_with_source_url,
            starting=starting, report=report, done=done,
            unwritten=unwritten,
            note=lambda k, line: session.note(line),
            # Asked above, labels and all: no second inspect on that
            # host while the drain holds its claim.
            held_asked=True)
        for k, target, _success, msg, last_group in results:
            if target is None:
                text = self._drain_skipped_text(k, msg, since=since)
                seam.tell(text)
                # Held at the batch's own check, after "running" was
                # shown: the status message says so too, and does not
                # stay at "running".
                session.skipped(k, text)
                return None
            return last_group
        return None

    def _seam(self):
        """The broadcast seam main.py wires, or one over the notifier
        alone for an engine nobody wired."""
        seam = getattr(self, "broadcast", None)
        if seam is None:
            from broadcast import Broadcast
            seam = Broadcast(notifier=getattr(self, "notifier", None))
        return seam

    def _checker_for_key(self, key):
        """The checker of the host a queue key names, or None when no
        managed host is called that (run_keys then refuses the key)."""
        from container_store import split_host_key
        host_name = split_host_key(key)[0]
        hosts = getattr(self, "hosts", None) or ()
        if host_name in (None, "", LOCAL_HOST):
            for h in hosts:
                if getattr(h, "is_local", False):
                    return getattr(h, "checker", None)
            return getattr(self, "local_checker", None)
        for h in hosts:
            if getattr(h, "name", None) == host_name:
                return getattr(h, "checker", None)
        return None

    def _group_of_key(self, key):
        """The id of the group a queued container belongs to on its own
        host, or None — the lookup Telegram's `_group_of` does."""
        try:
            from container_store import split_host_key
            host_name, name = split_host_key(key)
            gid, _group = host_store(self, host_name).get_group_for_container(
                name)
            return gid or None
        except Exception:                                   # noqa: BLE001
            return None

    def _key_label(self, key):
        """`web` locally, `web @nas` on a remote host — how the buttons
        and the result lines name it."""
        from container_store import split_host_key
        host, name = split_host_key(key)
        return name if host == LOCAL_HOST else f"{name} @{host}"

    def _key_display(self, key):
        """A queue key the way the result lines name a container
        (`_display_name`): `` `web` @nas ``."""
        from container_store import split_host_key
        host, name = split_host_key(key)
        return self._display_name({"name": name, "host": host})

    def _drain_skipped_text(self, key, why, since=None):
        """The sentence for a queued key `run_keys` ran nothing for.

        `since` is when the entry was queued (None: not known)."""
        if why == "pin_list_unreadable":
            return self._t("update_queue_skipped_pin_list",
                           name=self._key_label(key))
        if why in ("pinned", "pinned_label", "excluded"):
            # Held right before the update, after the drain's own
            # question: pinned during its wait (Q16g).
            return self._t(f"update_queue_skipped_{why}",
                           name=self._key_label(key))
        if why == "host_unknown":
            from container_store import split_host_key
            hosts = getattr(self, "hosts", None)
            names = [h.name for h in hosts] if hosts else [LOCAL_HOST]
            return self._t("update_queue_skipped_host_unknown",
                           name=self._key_label(key),
                           host=split_host_key(key)[0],
                           hosts=", ".join(f"`{n}`" for n in names))
        if why == "no_pending_updates":
            # No usable pending file. That used to come out as a nameless
            # "No pending updates found", once per entry, under the green
            # results of the very containers it meant (Q16h). A file that
            # is there but cannot be read is not "already done": nobody
            # can tell, and the entry is named with that.
            path = getattr(self.config, "pending_file", None)
            if path and os.path.exists(path):
                return self._t("update_queue_skipped_pending_unreadable",
                               name=self._key_label(key))
        # The pending entry is gone: no file ("Update all" deletes it when
        # it is done), or a file without this key. That alone says
        # nothing about how: "Update all" empties the list also for a
        # container whose update FAILED, and "was already updated" came
        # for exactly that one (Q16i, measured on 2ddd2a0). So "already
        # updated" only on evidence — a success for this key in the update
        # history since it was queued — and otherwise the neutral, named
        # sentence.
        if self._updated_since(key, since):
            return self._t("update_already_done", name=self._key_label(key))
        return self._t("update_queue_skipped_not_listed",
                       name=self._key_label(key))

    def _updated_since(self, key, since):
        """True when the update history has a success for exactly `key`
        (its name on its host) at or after `since` (a `time.time()`).

        The history stores whole seconds of local time, so `since` is
        taken down to its second: an update that finished in the second
        the entry was queued counts. Anything that cannot be read, or no
        `since`, is no evidence: False."""
        if since is None:
            return False
        path = getattr(getattr(self, "config", None), "history_file", None)
        if not path:
            return False
        try:
            import json as _json
            with open(path, encoding="utf-8") as f:
                rows = _json.load(f)
            from container_store import split_host_key
            host, name = split_host_key(key)
        except Exception:                                   # noqa: BLE001
            return False
        if not isinstance(rows, list):
            return False
        floor = int(since)
        for h in reversed(rows):
            if not isinstance(h, dict) or h.get("success") is not True:
                continue
            if h.get("container") != name:
                continue
            if (h.get("host") or LOCAL_HOST) != host:
                continue
            try:
                ts = time.mktime(time.strptime(str(h.get("timestamp", "")),
                                               "%Y-%m-%d %H:%M:%S"))
            except (ValueError, OverflowError):
                continue
            if ts >= floor:
                return True
        return False

    def _say_drain(self, key, params):
        """What the drain reports, to every channel. Containers are
        named with their host (`web @nas`), as the result lines and the
        other drain sentences name them. Until Q16h they were named the
        short way Telegram's drain had, and on two hosts `web`, `web`
        said nothing about which ones did not run."""
        if key == "entry_failed":
            text = (f"❌ `{self._key_label(params['key'])}`: "
                    f"{params['error'][:200]}")
        else:
            kw = {k: v for k, v in params.items() if k != "keys"}
            kw["names"] = ", ".join(f"`{self._key_label(k)}`"
                                    for k in params["keys"])
            text = self._t(key, **kw)
        self._seam().tell(text)

    def _hand_on_selfupdate(self):
        """Start a self-update that queued behind a drained entry. The
        drainer's `after` when the kick brought none."""
        ctx = getattr(self, "selfupdate_ctx", None)
        if ctx is None:
            return
        try:
            import selfupdate
            selfupdate.run_queued(ctx)
        except Exception as e:                              # noqa: BLE001
            print(f"Queued self-update hand-over failed: {clip(e)}")

    def sweep_queue(self, drain):
        """Pick up queued work that nobody is going to drain.

        `drain()` works the queue off — `kick_drain` everywhere since
        Q13: the Telegram poll loop, the scheduler's `_after_tick` and
        the drainer on its way out all hand it in. This only decides
        whether to call it.

        The drain used to run in exactly one place: at the end of a
        Telegram single update, once it had let go of the lock. The lock
        itself is taken in many more — the scheduled run, the Web UI, a
        self-update and further Telegram paths among them. Queue
        something while one of THOSE is holding it and the entry waits
        for the next Telegram single update to finish, however long that
        takes.

        Measured on my own instance, 23.10.2026: three
        buttons pressed at 19:15:17, :21 and :22 (audit log). The second
        came back "queued — position 2" and the third "already in the
        queue", neither of which made sense for a first press. The queue
        had been holding an entry since an earlier day, and both
        portainers were then updated within the same minute once an
        unrelated 2.3 GB update happened to end. Nothing was lost; it
        simply sat there, and the person pressing the button was told
        something that read like a correction.

        Called once per poll cycle, so a stranded entry now waits
        seconds — and since Q13 once per scheduler pass too, which is
        what an install without Telegram has (30 to 60 s, see
        `Scheduler._after_tick`). Every release kicks the drainer
        anyway; the sweeps are for what a release does not cover (a
        drainer that lost its claim, or a kick that raised). Until Q16h
        that included `selfupdate.start`, which gives the lock back by
        hand; it kicks the drainer itself now. Cheap when
        there is nothing to do: one lock, one truth test.

        Never raises — this runs inside the listener loop, and taking
        that down to retry a queued update would be a far worse trade.

        A waiting cleanup (C1) is picked up here the same way: its gate
        starts when nothing goes before it (`cleanup_queue.kick`), so a
        release that went around `release_update` leaves it at most one
        sweep.
        """
        _kick_waiting_cleanup(self)
        try:
            if not self.has_queued_updates():
                return
            # Somebody is working: they will either drain it themselves
            # or leave it for the next sweep. Racy by nature and
            # harmless — the drain claims per entry and leaves the entry
            # where it is if it loses. Per host since P1: an entry whose
            # host is free is drained while another host is busy — but
            # not while a self-update waits for that other host, which
            # takes every host once they are free.
            if self.update_claimed and (
                    getattr(self, "_queued_selfupdate", None)
                    or all(self.host_busy(h) for h in self.queued_hosts())):
                return
            drain()
        except Exception as e:                              # pragma: no cover
            print(f"Queue sweep failed: {e}")

    def _manages_host(self, name):
        """Whether `name` is a host this engine manages: the local one
        always, any other only while the registry holds it. No registry
        (a single-host install) knows nothing but the local host — the
        same reading `run_updates`' `_checker_of` refuses on."""
        if name in (None, "", LOCAL_HOST):
            return True
        return any(getattr(h, "name", None) == name
                   for h in (self.hosts or ()))

    def _wait_after_last_recreate(self, host_name, name):
        """Wait what the batch would have waited between the last
        recreate and this one: the cooldown of the container that ran
        last, plus its group's pause when `name` is in the same group on
        the same host — counted from when that recreate finished, so
        whatever time has passed since is not waited again.

        Inside one batch those two waits come from `_maybe_cooldown`
        after a container and the group pause before the next. A single
        update is a batch of one, and the drain runs every queued entry
        as one under its own claim, so without this neither wait ever
        happened between a tap and what was queued behind it. In the
        same order as the batch: the cooldown first, then the pause.
        """
        # This host's last recreate only (P1): a cooldown protects the
        # machine it ran on, and with hosts updating side by side the
        # last recreate anywhere was as often as not another host's.
        last = (getattr(self, "_last_recreate", None) or {}).get(host_name)
        if not last:
            return
        l_host, l_group, l_name, at = last
        cooldown = host_store(self, l_host).get_cooldown(l_name) or 0
        pause = 0
        if l_group:
            groups = host_store(self, host_name).get_groups() or {}
            g = groups.get(l_group) or {}
            if name in (g.get("containers") or []):
                pause = int(g.get("wait_seconds", 0) or 0)
        elapsed = _now(self) - at
        cooldown_left = max(0, cooldown - elapsed)
        pause_left = max(0, cooldown + pause - elapsed) - cooldown_left
        if cooldown_left > 0:
            print(f"Update cooldown: waiting {cooldown_left:g}s after "
                  f"{l_name} before {name}")
            _wait(cooldown_left, self)
        if pause_left > 0:
            _wait(pause_left, self)

    def run_keys(self, keys, *, checker_for, group_of=None, enrich=None,
                 starting=None, report=None, done=None, note=None,
                 pending_file=None, held_asked=False, unwritten=None):
        """Update the containers behind `keys`, one after the other.

        The body of what used to be Telegram's single update, without the
        words: look each key up in the pending file, say it is in flight,
        run it through the shared batch (`_process_update_batch`, one
        entry, on `checker_for(key)`), take the entry out of the file,
        and stop saying it is in flight. The caller holds the update lock
        for the whole call; this neither claims nor releases it.

        Through the batch since Q11c, so a single update gets what
        "Update all" gives the same container: the netns snapshot, the
        cleanup after a full disk, a group head's dependents restarted,
        and its result reported to the other channels through the
        broadcast seam (the caller's `report` only says it in its own
        chat). And what the batch does between two of its entries is
        done between the last recreate and this one: the cooldown of the
        container that ran before, and the group's pause when both are
        in the same group (`_wait_after_last_recreate`). The drain runs
        one key per claim, so without that a queued group-mate never got
        the group's wait and a cooldown never held anything back.

        One batch per key, in the order given, not one per host: every
        caller passes a single key (a tap, a drained entry), and a queue
        keeps its own order. Group order inside a batch only means
        something with several entries.

        Two places where it is not what "Update all" does with the same
        containers. The prune "Update all" runs once per batch when the
        local disk is past DISK_WARN_PERCENT is left out here (once per
        key would be once per tap; a single update never had it). And a
        group-mate still queued behind a tapped head is not in the head's
        batch, so the head's cascade restarts it (and waits for the
        head's health) before its own update recreates it; "Update all"
        leaves in-batch members to their own update. Left so on purpose:
        the queued member's netns snapshot is taken only once the head
        has been recreated, and `netns_target_name` resolves the owner
        through the id the head's recreate retired — that is my reading
        of the code, not run against a daemon — so for a queued sidecar
        it is the cascade that puts it back onto the head first.

        Returns `(results, all_done)`. One result per key, in order:
        `(key, target, success, msg, last_group)`. `target` is the
        pending entry that ran, or None when nothing ran — then `msg` is
        `"no_pending_updates"` (no usable file at all), `"not_pending"`
        (the file has no entry for this key), `"host_unknown"` (it has
        one, but for a host this engine does not manage), or what
        `held_back` answered (`"pinned"`, `"pinned_label"`, `"excluded"`,
        `"pin_list_unreadable"`; the entry stays in the file) and
        `success` is None. `held_back` is asked before the key is marked
        or `starting` is called (pins and the setting), and by the batch
        right before the update (labels too). A key with no entry that is
        pinned, excluded or labelled so gets that answer instead of
        `"not_pending"` (UX8): a check leaves such a container out of the
        file, and the pin is the reason it is not there. `held_asked` says
        the caller asked `held_back` with labels for these keys a moment
        ago and found nothing (the drain does): then a key with no entry
        is "not_pending" without asking its host again. A raising
        `update_container` is a failure with its error as
        `msg`, clipped the way the batch clips it (`errfmt.clip`; until
        Q11c the single update cut at 200 characters and lost the end).
        `last_group` is `group_of(key)` after a failure and None after a
        success — the group a failure takes out of the queue. `all_done`
        is True when an entry was taken out and the file is empty after.

        The hooks are the caller's, so the words and the stand-ins the
        tests put on a bot stay where they were:

        * `enrich([entry])` resolves the release link before the result
          is said (the result line and the other channels' card both
          carry it). Called before the key is marked or `starting` is,
          as before Q11c; the batch is handed a no-op in its place. A
          lookup that raises is logged and the key runs without a link;
        * `starting(key, target)` is called once the key is marked in
          flight, before the wait for the last recreate and the update.
          It is a hook rather than part of the result because the
          "Updating …" line has to go out while the update runs (and
          while it waits), not after it;
        * `report(key, entry, success, msg)` is called as soon as the
          batch has told the other channels, before the entry leaves the
          file: a file that cannot be rewritten (a full disk) must not
          swallow the report of an update that ran. `entry` is the
          batch's copy of the pending entry, with its link;
        * `note(key, line)` gets every other line the batch wrote for
          the key: a group head's cascade, the cleanup after a full
          disk. Without it they are only in the batch's return;
        * `done()` is called once, when the entry just taken out was the
          last one in the file — exactly when `all_done` comes back
          True, but while that key is still marked in flight. The "all
          done" line goes out there: a second tap on the same container
          while it is being sent must still be answered "the same one is
          running", not be queued (Q11a review, measured);
        * `group_of` is the caller's; without one no failure names a
          group (the engine has no group lookup of its own);
        * `unwritten(key, error, updated)` is called when the entry
          could not be taken out of the file (`error` is the OSError of
          the write, `updated` whether the update itself succeeded), so
          the caller can say the disk in its own words
          (`pending_unwritten`). Without one it is a log line;
        * `pending_file` is the file to read and rewrite; this engine's
          own config names it when None.

        The file is read once, before the first key, to find the
        entries; each removal reads it again and writes it under
        `pending.LOCK` (P1). Until P1 each write came from that first
        copy, and an entry another writer took out during the minutes of
        an `update_container` came back with this key's write (measured
        in the Q11a review) — with hosts updating side by side, two of
        these calls did that to each other. A host that
        stops answering is a failure like any other: the batch takes a
        netns snapshot that raises as that container's failure. A key
        that raises past its own report (a report raising twice) ends
        the call there: its in-flight mark goes, the keys after it do
        not run, and the error reaches the caller instead of any
        results. The file write failing is not one of those any more:
        the key's result is returned as it was, `unwritten` hears the
        error, the entry stays in the file (and in this call's copy of
        it), and neither `done` nor `all_done` says the list is empty.
        Until then the write raised
        out of here after the result had been said: a tap's thread died
        with a traceback and the drainer reported a successful update
        as failed (both measured with the write made to fail).
        """
        import pending as _pending
        from container_store import split_host_key
        if enrich is None:
            enrich = self._enrich_with_source_url
        if group_of is None:
            def group_of(key):
                return None
        if pending_file is None:
            pending_file = self.config.pending_file
        results = []
        written = False
        updates = _pending.load(pending_file)
        for key in keys:
            try:
                if updates is None:
                    # No file, or one nothing can read (cut off mid-write,
                    # edited by hand): nothing is pending that this could
                    # act on. A file holding `[]` is a different answer —
                    # the last single update leaves exactly that — and
                    # goes on to "not pending".
                    results.append((key, None, None, "no_pending_updates",
                                    None))
                    continue
                host_name, name = split_host_key(key)
                target = next((u for u in updates
                               if _pending.key_of(u) == (host_name, name)),
                              None)
                if not target:
                    # A check leaves a pinned or excluded container out,
                    # so a tap on its old button finds no entry. The pin
                    # is the reason, and the answer says that one (UX8,
                    # my live test 22.11.2026: "not in update list" for a
                    # container I had pinned). Labels too: the check
                    # leaves those out as well. Only on a host this
                    # engine manages; Telegram's `checker_for` falls back
                    # to the local checker for any other.
                    why = None
                    if self._manages_host(host_name) and not held_asked:
                        why = self._held_now(key, checker_for(key),
                                             labels=True)
                    if why not in ("pinned", "pinned_label", "excluded"):
                        why = "not_pending"
                    results.append((key, None, None, why, None))
                    continue
                if not self._manages_host(host_name):
                    # Pending, but for a host that has left DOCKER_HOSTS
                    # since (a button or a queued tap from before). What
                    # `checker_for` hands back for it is another machine:
                    # Telegram's falls back to the local checker, and the
                    # local container of the same name was updated (Q11b,
                    # measured in the callback matrix). Nothing runs, the
                    # entry stays. After the lookup on purpose: a key
                    # that is not pending still answers "not pending".
                    results.append((key, None, None, "host_unknown", None))
                    continue
                ck = checker_for(key)
                if ck is None:
                    # Nobody can reach that host: the same answer, before
                    # anything is marked or waited for.
                    results.append((key, None, None, "host_unknown", None))
                    continue
                # Pinned or excluded already: answered here, before the
                # mark, `starting` and the wait (UX8). The batch's own
                # check came only after "Updating …" had gone out, so a
                # tap on a pinned container said it would update and then
                # that it would not. Pins and the setting only, which ask
                # no host; a label is read by the batch right before the
                # update, as before, and so is a pin set during the wait.
                why = self._held_now(key, ck, labels=False)
                if why is not None:
                    results.append((key, None, None, why, None))
                    continue
                # A copy, because the batch writes into its entries (the
                # link, the netns owner) and the file must not get those.
                # The link is looked up here, before anything is marked
                # or said, as before Q11c (left to the batch, it ran
                # after "Updating …"). A lookup that raises is logged and
                # the update goes on without the link: a missing link is
                # cosmetic. Until the Q11c follow-up it ended the call
                # with nothing said, the entry and the queue behind it
                # stuck (review, measured).
                entry = dict(target)
                try:
                    enrich([entry])
                except Exception as e:              # noqa: BLE001
                    print(f"Link lookup for {key} failed, updating "
                          f"without a link: {clip(e)}")
                # Say what is running, where the rest of the program can
                # see it: the Web UI's "updating" badge, and a second tap
                # that has to know this one is already in flight. Before
                # the wait below: the entry is off the queue and this
                # call's, so a tap during the wait is "the same one".
                self.mark_updating(key, target.get("new_version") or "")
                # Said before the wait, not after: a cooldown can be
                # minutes, and the chat would show nothing but the toast
                # until it was over (Q11c review). The Web UI's badge
                # already says "updating" from the mark above.
                if starting is not None:
                    starting(key, target)
                self._wait_after_last_recreate(host_name, name)
                # Through the shared batch (Q11c), so a tap gets what
                # "Update all" gives the same container: the netns
                # snapshot, the ENOSPC cleanup, the group head's cascade
                # and the report to the other channels. The link is on
                # `entry` already, so the batch looks up none. A netns
                # snapshot that raises is that container's failure there.
                outcome = []

                def on_result(u, success, msg, key=key, entry=entry):
                    outcome.append((success, msg))
                    if report is not None:
                        report(key, entry, success, msg)
                # What the batch raises outside its per-container guard
                # ends the call, and the entry stays in the file. A
                # report that raises is not that: the batch logs it with
                # the container's name and the outcome stands. For a tap
                # `report` IS the result line in the chat, so a report
                # that could not be rendered leaves the tapper without a
                # result sentence (only the log has it). I left it so:
                # a sentence for that case needs words in every language.
                held = {}
                lines, _n, _m = self._process_update_batch(
                    [entry], ck, auto=False, enrich=lambda us: None,
                    checker_of=lambda u, ck=ck: ck,
                    on_result=on_result, marks=False,
                    proactive_cleanup=False, snapshot_fails_entry=True,
                    held=held)
                if held:
                    # Pinned or excluded right before its update (Q16g):
                    # nothing ran, the entry stays in the file.
                    results.append((key, None, None,
                                    next(iter(held.values())), None))
                    continue
                if not outcome:
                    # One entry, not auto, in a batch of its own: the
                    # batch skips it only when it refuses the checker,
                    # which `ck is None` above already answered. Kept so
                    # that a batch that ran nothing is never read as a
                    # result.
                    results.append((key, None, None, "host_unknown", None))
                    continue
                # One outcome per container: the batch no longer tells a
                # report that raised a second time as a failure, so the
                # last one is the only one.
                success, msg = outcome[-1]
                last_group = None if success else group_of(key)
                if note is not None:
                    # What the batch said beside the result line: the
                    # cascade, the cleanup after a full disk.
                    said = {_result_line(
                        self, update_result.of_update(entry, ok, m))
                        for ok, m in outcome}
                    for line in lines:
                        # A host that did not answer: the tap's own result
                        # line carries the failure — the CLI's own words,
                        # such as its timeout, not the host sentence — and
                        # the batch's line naming the dead host is not
                        # sent beside it as a second note (pre-tag audit
                        # of 3.0, P20, measured with test_single_update_
                        # report's stand-in).
                        if line not in said and getattr(getattr(
                                line, "result", None), "why",
                                "") != "host_dead":
                            note(key, line)
                # Matched on (host, name): another host's same-named
                # entry must survive. Read again and written under the
                # file's lock (P1): this copy is from before the update,
                # minutes ago, and another host's update finishing in the
                # meantime took its own entry out — written from here it
                # came back. A file gone since then has nothing left in
                # it; one that cannot be read gets this copy, as before.
                #
                # A write that fails (the data directory full) is the
                # caller's to say, not this key's failure: the update
                # ran and its result is out. `updates` then stays what
                # the file holds, the entry included, so nothing below
                # calls the list empty.
                with _pending.LOCK:
                    fresh = _pending.load(pending_file)
                    if fresh is not None:
                        updates = fresh
                    elif not os.path.exists(pending_file):
                        updates = []
                    left = [u for u in updates
                            if _pending.key_of(u) != (host_name, name)]
                    unwrote = _write_or_error(pending_file, left)
                    if unwrote is None:
                        updates = left
                if unwrote is None:
                    written = True
                else:
                    # Outside the lock: the caller's sentence is a send.
                    print(f"Could not take {key} out of {pending_file}: "
                          f"{clip(unwrote)}")
                    if unwritten is not None:
                        try:
                            unwritten(key, unwrote, bool(success))
                        except Exception as e:      # noqa: BLE001
                            print("Could not say that the pending list "
                                  f"was not written: {clip(e)}")
                results.append((key, target, success, msg, last_group))
                if not updates and done is not None:
                    # Nothing left in the file, so every key after this
                    # one is "not_pending": this is the all-done moment,
                    # said before the mark below goes.
                    done()
            finally:
                self.clear_updating(key)
        return results, (written and not updates)

    def cleanup_guarded(self, checker, *, after=None):
        """Image cleanup under the update lock (#2 follow-up, @famewolf).

        `docker image prune -a` filters on image CREATION time, so an
        image built upstream days ago but pulled seconds ago is fair
        game — pruning during an update's pull→run window would delete
        the image the update is about to run. Going through the same
        lock closes that window for every trigger: Telegram /cleanup,
        Discord /cleanup, the Web UI button, the disk-warning cleanup and
        the post-update one.

        Returns `(ok, msg)` from `cleanup_images`, or `(None,
        "cleanup_busy")` when an update flow holds the lock. That second
        one is the KEY, not the sentence: each chat says it in its own
        language. A skipped cleanup is never dangerous — the next trigger
        simply runs it — so the lock is not waited for, and callers
        decide how loudly to report the skip.

        `after` is the caller's self-update handoff; it runs once the
        lock is back, and only when this cleanup had it.

        Since P1 the claim is every host: busy while any host still
        updates, and no host starts while it prunes
        (test_parallel_hosts.py, section 4). It answers busy rather
        than waiting; the waiting is `queue_cleanup`'s, which the front
        ends hand `container_flags.cleanup` (C1). Busy too while updates
        are queued — they go before a cleanup, except during the
        scheduled pass's hold — and while a queued cleanup waits: one
        asked for now must not prune past its gate (`_cleanup_must_wait`).
        """
        if _cleanup_must_wait(self):
            return None, "cleanup_busy"
        if not self.claim_update():
            return None, "cleanup_busy"
        # A scheduled pass that begins now waits for this prune instead
        # of skipping its hosts (`claim_update_behind_prune`); the
        # release takes the mark back.
        self._pruning = True
        try:
            return checker.cleanup_images()
        finally:
            self.release_update(after=after)

    def queue_cleanup(self, hosts, *, checker_for, deliver, channel):
        """Queue a cleanup of `hosts` behind the updates, or join the one
        waiting (C1, `cleanup_queue`). Returns the Reply to answer with,
        or None when nothing may be queued (a stop, a swap).

        `deliver(Outcome)` hears the result from the gate's thread;
        `channel` names the asker, so one asking again is told once.
        """
        import cleanup_queue
        return cleanup_queue.queue(self, hosts, checker_for=checker_for,
                                   deliver=deliver, channel=channel)

    def kick_cleanup(self):
        """Start a waiting cleanup's gate when nothing goes before it.
        Never raises."""
        if getattr(self, "_queued_cleanup", None) is None:
            return
        import cleanup_queue
        cleanup_queue.kick(self)

    # ── Neutral orchestration helpers ──────────────────────────────────
    # Telegram-agnostic building blocks (no send_message, no inline
    # keyboards) moved off TelegramBot (v2 groundwork). The bot keeps a
    # thin delegator for each so the update paths still living on the bot
    # (_process_update_batch, handle_autoupdates, notify_updates, …) keep
    # calling self._X, and so the tests that monkeypatch bot._X on an
    # instance keep shadowing them. Where a helper needs the registry
    # `checker`, it stays a PARAMETER — the engine holds no persistent
    # checker reference.

    def _is_major_bump(self, update, checker):
        """Detect whether the available update for `update` is a SemVer major
        bump.

        Strategy: parse the container's current image tag as SemVer; if that
        succeeds, query the registry for the highest matching SemVer tag and
        compare majors. Containers using `:latest` or non-SemVer tags can't
        be majored-detected reliably without pulling — the gate transparently
        becomes a no-op for those (returns (False, None, None)).

        Returns (is_major, current_tag, candidate_tag).
        """
        image = update.get("image", "")
        try:
            registry, repo, tag = checker._parse_image(image)
        except Exception:
            return False, None, None
        if not registry or not tag:
            return False, None, None
        cur = checker._parse_semver(tag)
        if cur is None:
            return False, None, None
        best_tag, best_parsed = checker.get_highest_semver_tag(registry, repo, tag)
        if not best_parsed:
            return False, None, None
        return best_parsed[0] > cur[0], tag, best_tag

    def _resolve_update_policy(self, name, checker):
        """The effective update policy for a container (v1.53.0, roadmap #2).

        Precedence: the `docksentry.policy` container label wins over the
        global `UPDATE_POLICY` env default. Valid values are `all`, `minor`
        and `patch`; anything else (or an unreadable label) falls back to
        `all` — fail-open, so a typo never silently freezes a container's
        updates. Mirrors the label-over-toggle precedence used for
        auto/ask-major (#42, @LeeNX)."""
        if checker is not None:
            try:
                labels = checker.get_container_labels(name) or {}
                raw = labels.get("docksentry.policy")
                if raw is not None:
                    v = raw.strip().lower()
                    return v if v in ("all", "minor", "patch") else "all"
            except Exception:
                pass
        pol = (getattr(self.config, "update_policy", "all") or "all").strip().lower()
        return pol if pol in ("all", "minor", "patch") else "all"

    @staticmethod
    def _policy_allows_level(policy, level):
        """Does `policy` permit auto-applying a `level` bump? `all` allows
        everything; `minor` allows minor+patch (blocks major); `patch`
        allows patch only. An unknown `level` (None — we couldn't classify
        the bump) is ALWAYS allowed: fail-open, never skip something we
        couldn't classify. An unknown policy also fails open to allow."""
        if level is None:
            return True
        if policy == "minor":
            return level in ("minor", "patch")
        if policy == "patch":
            return level == "patch"
        # "all" or any unrecognised policy → allow
        return True

    def _age_decision(self, u, checker):
        """Whether this update is too fresh to apply unattended.

        Returns None to allow, or `(days_old, required)` to hold back.

        Two independent reasons people ask for this, and the second is the
        one that makes it more than a preference. Risk deferral — "let
        someone else find the broken release first" — and supply chain: a
        compromised image is usually noticed within days, so not being the
        first to pull it is a real defence. It is the one gap in an
        otherwise complete safety chain here, which already has approval
        gates, semver caps, health-gated rollback, update windows and
        maintenance mode.

        The AUTO path only. A person pressing the button has decided; this
        is about what happens while nobody is watching — the same line as
        `docksentry.auto=false` versus monitor-only.

        `new_created` comes from the remote image's OCI config blob and is
        fetched for every container that has an update, so this costs
        nothing extra. When it is missing the update is ALLOWED: the gate
        cannot judge what it cannot see, and failing closed here would
        silently stop updates for every image whose registry does not
        expose a build date — the same trap `UPDATE_POLICY` fell into.
        """
        required = int(getattr(self.config, "min_image_age_days", 0) or 0)
        try:
            raw = (checker.get_container_labels(u["name"]) or {}).get(
                "docksentry.min-age")
            if raw is not None:
                required = max(0, int(str(raw).strip()))
        except Exception:
            # Broad on purpose. Reading a label means talking to the daemon,
            # and a daemon hiccup must not take the whole auto-update
            # decision with it — the global setting still applies. Narrower
            # catches let a RuntimeError through, which my own test found
            # before this shipped.
            pass
        if required <= 0:
            return None
        created = (u.get("new_created") or "").strip()
        if not created:
            return None
        from datetime import datetime, timezone
        try:
            built = datetime.strptime(created[:10], "%Y-%m-%d").replace(
                tzinfo=timezone.utc)
        except ValueError:
            return None
        days = (datetime.now(timezone.utc) - built).days
        if days >= required:
            return None
        return days, required

    def _policy_decision(self, u, checker):
        """Decide whether the update `u` is held back by its container's
        update policy on the AUTO path (v1.53.0). Returns None when the
        update is allowed, otherwise `(level, old, new)` describing the
        blocked bump for the "held back" message.

        Classification reuses the version info Docksentry already computes
        (`old_version` / `new_version`, set best-effort by check_all from
        OCI labels / semver tags). If either is missing we fall back to the
        image tag when it's a full semver, but keep it simple — an
        unclassifiable bump is allowed (fail-open)."""
        policy = self._resolve_update_policy(u["name"], checker)
        if policy == "all":
            return None
        old = (u.get("old_version") or "").strip()
        new = (u.get("new_version") or "").strip()
        # Best-effort fallback: derive `old` from a full-semver image tag
        # when the OCI-label version wasn't available.
        if not old and checker is not None:
            try:
                _, _, tag = checker._parse_image(u.get("image", ""))
                if tag and checker._parse_semver(tag):
                    old = tag
            except Exception:
                pass
        try:
            level = checker._bump_level(old, new)
        except Exception:
            level = None
        if self._policy_allows_level(policy, level):
            return None
        return (level, old, new)

    def _restart_group_dependents(self, head_name, dependents, checker, max_wait=30):
        """After the head of a group is recreated, bring its dependents back
        onto the new head. Waits up to `max_wait` for the head to be healthy.

        A netns sidecar (`network_mode: container:<head>`) can't just be
        `docker restart`-ed once the head was recreated — it still references
        the head's dead old ID and the restart fails (#8). Those are
        *recreated* against the head's current name (via
        checker.recreate_dependent). Non-netns group members are still just
        restarted (cheaper, sufficient).

        Returns a one-line user-facing result string for the update report.
        A health check or a dependent that raises ends up in that string,
        not as an exception: by the time this runs the head's result has
        been reported, and the batch would report it again as failed."""
        # Use the checker's canonical 3-tuple _wait_healthy (outcome, state,
        # health) — NOT a bot-local one. A stray bool-returning duplicate here
        # caused "cannot unpack non-iterable bool object" mid-cascade (#2,
        # @famewolf): the head updated fine, then the dependents kick crashed.
        #
        # A health check that raises is a head whose health is unknown,
        # and the dependents are fixed anyway, as for one that is not
        # healthy. It used to raise out of here into the batch's except
        # after the head's ✅ had gone out: a second, failing report for
        # an update that ran, and its group-mates dropped (review of
        # Q11c: a host that stops answering right after the recreate
        # raises TimeoutExpired from `_restart_count`).
        try:
            outcome, _, _ = checker._wait_healthy(head_name, max_wait)
        except Exception as e:                      # noqa: BLE001
            outcome = None
            print(f"⚠ {head_name}: health check failed ({clip(e)}) "
                  f"— fixing dependents anyway")
        if outcome is not None and outcome != "healthy":
            print(f"⚠ {head_name} not healthy ({outcome}) after {max_wait}s — fixing dependents anyway")

        backend = getattr(checker, "backend", None)
        if backend is None:
            import container_backend as _cb
            backend = _cb.default_backend()

        # `failed` carries (name, reason). The reason used to be printed to
        # the console and dropped from the notification, so the message said
        # "failed 1 (x)" and nothing else — @famewolf spent ten days with a
        # dead nzbhydra2 because the one line that could have told him what
        # was wrong went to a log he had no reason to open (#2).
        recreated, restarted, failed = [], [], []
        for dep in dependents:
            # A cleanup that waits for the updates, or is asked for while
            # this one is at it, watches what Docksentry touched: the
            # cascade recreates or restarts this one just as an update
            # would. Said here for the plain restart below, which no
            # method of the checker stands around; `recreate_dependent`
            # and `recover_dependent` say it themselves as well.
            import cleanup_queue
            _flight = cleanup_queue.begin(backend, dep)
            try:
                # Through the checker's OWN backend, not a hardcoded `docker`:
                # this runs against whichever CLI and whichever host that
                # checker drives. Hardcoding it meant a Podman install
                # (CONTAINER_CLI=podman) called a binary it may not have, and
                # a group on a remote host had its dependents restarted on
                # the LOCAL machine instead.
                nm = backend.inspect(
                    dep, fmt="{{.HostConfig.NetworkMode}}", timeout=10,
                ).stdout.strip()
                if not nm:
                    # The dependent is gone. Before reporting that, check
                    # whether it is gone because WE left it as `<dep>_old`
                    # — a recreate that was interrupted after the rename
                    # and before the rebuild leaves exactly that, and
                    # nothing used to pick it back up. @famewolf's
                    # nzbhydra2 sat like that for ten days while every run
                    # tried to restart a name that no longer existed (#2).
                    #
                    # Deliberately only `<dep>_old`, and only for a
                    # container we were asked about: a container somebody
                    # else named that way is theirs, not ours to move.
                    if getattr(checker, "recover_dependent", None) and \
                            checker.recover_dependent(dep):
                        restarted.append(dep)
                        print(f"Recovered {dep} from {dep}_old "
                              f"(left by an interrupted recreate)")
                        continue
                if nm.startswith("container:"):
                    ok, detail = checker.recreate_dependent(dep, head_name)
                    if ok:
                        recreated.append(dep)
                    else:
                        failed.append((dep, detail or UpdateEngine._t(
                            self, "eng_deps_no_reason")))
                        print(f"Failed to recreate netns dependent {dep}: {detail}")
                else:
                    # Not the container that carries our connection to
                    # this host: the restart goes through it, and a
                    # restart is a stop first (srv30, 06.12.2026).
                    refusal = getattr(checker, "endpoint_refusal", None)
                    said = refusal(dep, "restart") if refusal else ""
                    if said:
                        failed.append((dep, said))
                        print(f"Not restarting dependent {dep}: it carries "
                              f"the connection to its host")
                        continue
                    r = backend.restart(dep, timeout=30)
                    if r.returncode == 0:
                        restarted.append(dep)
                    else:
                        why = clip(r.stderr or "") or f"exit {r.returncode}"
                        failed.append((dep, why))
                        print(f"Failed to restart dependent {dep}: {why}")
            except Exception as e:                  # noqa: BLE001
                # Any exception, not only a subprocess one: a missing CLI
                # (FileNotFoundError) or a backend's own error is this
                # dependent's failure, with its reason. Left to raise, it
                # turned the head's report into a failure (see above).
                failed.append((dep, clip(e)))
                print(f"Fixing dependent {dep} crashed: {e}")
            finally:
                cleanup_queue.end(_flight)

        done = recreated + restarted
        ok_str = ", ".join(f"`{d}`" for d in done) if done else "—"
        # `UpdateEngine._t(self, …)`, not `self._t`: a live procedure
        # calls this with a bare namespace for `self`, and `_t` reads no
        # more than `self.config` (English without one).
        t = lambda key, **kw: UpdateEngine._t(self, key, **kw)  # noqa: E731
        head = f"`{head_name}`"
        if failed:
            # The failure gets its own lines, above the successes and with
            # the reason attached. It used to be a suffix on the success
            # line — "9 ok (…), failed 1 (…)" — which reads as good news at
            # a glance and was missed for ten days by the person it
            # happened to.
            lines = ["❌ " + t("eng_deps_failed", head=head, n=len(failed))]
            for name, why in failed:
                lines.append(f"   • `{name}`: {why}")
            if done:
                lines.append("🔁 " + t("eng_deps_ok", n=len(done),
                                      names=ok_str))
            return "\n".join(lines)
        return "🔁 " + t("eng_deps_recreated" if recreated
                         else "eng_deps_restarted", head=head, names=ok_str)

    @property
    def _batch_cleaned(self):
        """Whether the last batch on THIS thread pruned between its
        updates (`_process_update_batch`). Per thread since P1: "Update
        all" reads it after each host's batch to prune once per run, and
        a batch starting on another thread — another host's update,
        running beside it — reset the one shared flag underneath it."""
        return bool((getattr(_BATCH, "cleaned", None) or {}).get(id(self)))

    @_batch_cleaned.setter
    def _batch_cleaned(self, value):
        done = getattr(_BATCH, "cleaned", None)
        if done is None:
            done = _BATCH.cleaned = {}
        done[id(self)] = bool(value)

    def _maybe_cooldown(self, name, more_remaining, host=None):
        """After recreating `name`, pause for its configured update cooldown
        before the next container in the batch — but only when more updates
        follow. Lets a heavy (GPU/RAM) container's load peak settle so the
        next recreate doesn't contend for memory (#2, @famewolf).

        `host` picks whose cooldown applies (#7): two boxes may both run a
        `plex`, and only one of them is the one with 16 GB of RAM."""
        if not more_remaining:
            return
        cd = host_store(self, host).get_cooldown(name)
        if cd > 0:
            print(f"Update cooldown: waiting {cd}s after {name} before the next recreate")
            _wait(cd, self)

    def _process_update_batch(self, updates, checker, *, auto, enrich=None,
                              checker_of=None, on_result=None, marks=True,
                              proactive_cleanup=True,
                              snapshot_fails_entry=False, held=None,
                              progress=None, wait_cooldown=None):
        """Shared per-container update engine for BOTH the scheduled-auto
        path (handle_autoupdates) and the manual path (run_updates /
        "Update all"). This is the single source of truth that stops the
        two from drifting (#2, @famewolf): group-order sort + inter-member
        wait, the group-abort gate, the netns-owner-by-name snapshot,
        update_container, the restart-dependents cascade (success +
        head-rollback), per-container notifier results and the per-container
        cooldown all live here, once.

        `auto` toggles the one behaviour that is legitimately path-specific:
        the ask-before-major confirmation gate runs ONLY for auto — tapping
        "Update all" is itself the explicit "yes, including majors".

        `updates` is mutated in place (sorted, enriched, `netns_name` added).
        Returns (results, success_count, major_pending), where major_pending
        is a list of (name, old_version, new_version, host) deferred for the
        confirmation prompt. `results` are `update_result.Line`s, in the
        order they happened: each one `update_result.Result` (its
        `.result`) in Telegram's words (`_result_line`) — which is what
        the scheduled pass, the drain and the Web UI send, since their
        lines go to Telegram. Another channel renders `.result` itself
        (Discord: `result_render.discord`).

        Every piece of state read here — groups, ask-before-major,
        pending-major, cooldowns — is resolved for the host the individual
        update belongs to (#7), taken from its `host` key. An entry without
        one (written by a pre-#7 version) is the local host, which is also
        why a single-host install resolves everything to the raw store and
        behaves exactly as before.

        The keyword hooks are for `run_keys`, which runs a single update
        through here (Q11c); "Update all" and the scheduler pass none:

        * `enrich(updates)` resolves the release links instead of this
          engine's own resolver (Telegram hands in its own, the tests a
          stand-in);
        * `checker_of(u)` is the checker for an entry, instead of the
          registry lookup below; None still refuses it;
        * `on_result(u, success, msg)` is called once a container's
          outcome is reported to the other channels, in both the
          returned and the raising case, and for each entry of a host
          that did not answer (whose one card goes out at the end);
        * `marks=False` leaves the in-flight mark to the caller, who set
          it already and takes it away after its own last word;
        * `proactive_cleanup=False` leaves out the once-per-batch prune
          over a local disk past DISK_WARN_PERCENT (the cleanup after an
          ENOSPC failure stays). `run_keys` runs one batch per key, so
          "once per batch" would be once per tap and per drained entry —
          three prunes and three 🧹 lines for a tap with two entries
          queued behind it (Q11c review, measured). A single update
          never had that prune;
        * `snapshot_fails_entry=True` makes a netns snapshot that raises
          (a host that stops answering: TimeoutExpired from a remote
          backend) that container's failure, reported like a raising
          update, with nothing recreated. A raise that says the host
          itself did not answer (`container_flags.host_lost`) makes all
          of that host's entries one line instead (`"host_dead"`), none
          of them tried, the host asked once (F1). Without it the error
          leaves the batch before any container's guard, as it always
          has for the scheduler. Telegram's `run_updates`
          ("Update all", and /update <pattern> per host) asks for it
          since Q12, when its snapshot started reaching the remote
          host; Discord's /update and /updateall and the Web UI's
          worker since F1 (until then a dead host ended the request
          there, measured on 0af5304). For `run_keys` it
          left the tap at "Updating …" with nothing after it and the
          queue stuck (Q11c review, measured); before Q11c the single
          update took no snapshot and the same timeout came up inside
          `update_container`, where it was a failure.
        * `wait_cooldown=True` (manual runs only; the scheduled pass never
          waits) waits out the cooldown after the last recreate on a
          host before the first entry of that host, once per host, as
          the tap's `run_keys` does. Telegram's `run_updates` (Update
          all and the typed `/update`), Discord's /updateall and the
          Web's bulk ask for it; Discord's /update and the Web's single
          row do not. The entry's pins and the setting are asked again
          after a wait (see below).
        * `held` is a dict this fills with `{(host, name): why}` for the
          entries the pin check below kept from running, so the caller
          leaves their pending entries where they are.
        * `progress(results, current, remaining)` is called right before
          an entry's `update_container` (`current` is that entry), once
          its outcome is in (`current` None), and once at the end; with
          the result lines so far and the entries after `current` in the
          batch's own order (sorted, so the group order shows). Telegram's
          status message runs along on it (UX1). It may not raise into
          the batch: it is called guarded and a raise is logged.

        Every manual entry (`auto` False) is asked `held_back`, labels
        included, after the group's pause and before its cooldown wait
        and its `update_container`, not once for the batch. The first
        entry of a host after a wait (`wait_cooldown`, when it is
        asked for, not only when the wait really waited) is asked once
        more, pins and the setting only: a label changes with a recreate
        and nothing was recreated during the wait. A pending
        entry outlives a pin set after it was found, and every manual way
        that acts on the pending list ran past that pin on a free lock
        (Q16g, measured on main for the tap, "Update all", Discord and
        the Web UI). A held entry gets a line saying why, is not
        reported as a result, recreates nothing and does not abort its
        group. An unreadable pin list holds every entry (fail closed).
        The scheduled pass is left out: its check read the same pins and
        labels moments before, and its own gates follow.
        """
        _host_of = entry_host
        _stores = {}
        _checkers = {}
        self._batch_cleaned = False

        def _checker_of(u):
            """The checker whose backend actually reaches this entry's host.

            The batch used to run EVERY entry through the one checker its
            caller passed. The scheduled path passes the right one per
            host, but the manual paths — "Update all", /updates — hand
            over the LOCAL checker with a mixed list. For an @dock8520
            entry that meant: the remote-compose guard read
            `backend.name`, saw "local", stood down — and `docker compose`
            ran the local copy of the file against the LOCAL daemon.
            @famewolf's dockmox pulled dock8520's 2.4 GB CUDA images onto
            its own disk until it was full (#2); his local /cleanup then
            reclaimed 14 GB of images that were never meant to be there.

            Falls back to the caller's checker for the local host and for
            anything the registry cannot resolve — never to silently
            acting on the wrong machine.
            """
            h = _host_of(u)
            if h in (None, "", LOCAL_HOST):
                return checker
            if h not in _checkers:
                resolved = None
                for host in (self.hosts or ()):
                    if getattr(host, "name", None) == h:
                        resolved = getattr(host, "checker", None)
                        break
                _checkers[h] = resolved
            # None means the registry does not know this host — the
            # caller decides whether to refuse. Returning the fallback
            # here would blur "resolved to the same checker the caller
            # passed" (the scheduled per-host path, correct) with
            # "nobody knows this host" (refuse) — the first version of
            # this did exactly that, and the wiring test caught the
            # scheduled path refusing everything it was asked to do.
            return _checkers[h]

        def _store_of(u):
            h = _host_of(u)
            if h not in _stores:
                _stores[h] = host_store(self, h)
            return _stores[h]

        _groups_cache = {}

        def _groups_of(u):
            """That host's groups. Groups don't span hosts (#7), so the
            member lists here are always about one box."""
            h = _host_of(u)
            if h not in _groups_cache:
                _groups_cache[h] = _store_of(u).get_groups() or {}
            return _groups_cache[h]

        # (host, container_name) → (group_id, position). Keyed by host as
        # well as name because two hosts may each have a `plex`, in their
        # own groups, at their own positions.
        group_position = {}
        for u in updates:
            for gid, g in _groups_of(u).items():
                for pos, cname in enumerate(g.get("containers") or []):
                    group_position[(_host_of(u), cname)] = (gid, pos)

        def _gp(u):
            return group_position.get((_host_of(u), u["name"]))

        updates.sort(key=lambda u: (0,) + _gp(u) if _gp(u) else (1, "", 0))

        # Snapshot netns owners by NAME *before* any recreate (#2): a group
        # head recreated earlier in the batch changes ID, so sidecars still
        # referencing the old ID break — resolving to a stable name lets the
        # sidecars rejoin.
        #
        # With `snapshot_fails_entry` a raise is kept per entry and
        # becomes that container's failure below, in its own guard. Not
        # "no netns name and go on": a sidecar recreated without its
        # owner's name is the #2 breakage.
        #
        # A raise that says the host itself did not answer (a timeout,
        # `container_flags.host_lost`) is that host's for the rest of the
        # batch (F1): its other entries are not asked again, not handed
        # to the link resolver below and not tried, and the batch says
        # one line for the host instead of one per entry. Measured on
        # 0af5304: 20 entries on a host that had stopped answering cost
        # 20 snapshot timeouts (and three label reads each in the link
        # resolver before that), then 20 failure messages that notify,
        # each quoting Python's argv.
        snapshot_failed = {}
        dead_hosts = {}
        for u in updates:
            if _host_of(u) in dead_hosts:
                snapshot_failed[(_host_of(u), u["name"])] = \
                    dead_hosts[_host_of(u)]
                continue
            try:
                tn = checker.netns_target_name(u["name"])
            except Exception as e:
                if not snapshot_fails_entry:
                    raise
                snapshot_failed[(_host_of(u), u["name"])] = e
                from container_flags import host_lost
                if host_lost(e):
                    dead_hosts[_host_of(u)] = e
                continue
            if tn:
                u["netns_name"] = tn

        # The release links, after the snapshot (F1), so a host that just
        # did not answer is not asked for its labels once per entry.
        (enrich or self._enrich_with_source_url)(
            [u for u in updates if _host_of(u) not in dead_hosts]
            if dead_hosts else updates)
        # Its entries still get the link that needs no host (a manual
        # one, the registry's page), so the card of a single entry
        # carries the link it had before F1 (review of 8d996d6).
        _links = getattr(self, "link_resolver", None)
        for u in (updates if dead_hosts and _links is not None else ()):
            if _host_of(u) in dead_hosts and not u.get("source_url"):
                try:
                    u["source_url"] = _links.link_without_host(
                        u["name"], u.get("image", ""), host=u.get("host"))
                except Exception as e:                      # noqa: BLE001
                    print(f"Link for {u['name']} not resolved: {e}")
        #: The entries of a host that did not answer, by host: one line
        #: for each such host at the end.
        lost = {}

        _ask_cache = {}

        def _ask_major_list(u):
            h = _host_of(u)
            if h not in _ask_cache:
                _ask_cache[h] = _store_of(u).get_ask_before_major()
            return _ask_cache[h]

        batch_names = {(_host_of(u), u["name"]) for u in updates}
        results = []
        success_count = 0
        major_pending = []

        def _say(r):
            results.append(update_result.Line(_result_line(self, r), r))

        def _tick(current, rest):
            if progress is None:
                return
            try:
                progress(list(results), current, list(rest))
            except Exception as e:                          # noqa: BLE001
                print(f"Update progress could not be shown: {clip(e)}")
        # (host, group_id) pairs whose remaining members are skipped — a
        # failure on one host must not abort a same-named group on another.
        group_aborted = set()
        prev_group = None
        # "Update all" asks for the cooldown after the last recreate on a
        # host to be waited out before its first entry there, as a
        # single update does (`wait_cooldown`). Off by default: the
        # scheduled pass does not wait (decision 4), and `run_keys` and
        # the single taps wait on their own or never did.
        wait_cooldown = bool(wait_cooldown) and not auto
        waited_hosts = set()

        for idx, u in enumerate(updates):
            gp = _gp(u)
            u_host = _host_of(u)
            cur_group = gp[0] if gp else None
            abort_key = (u_host, cur_group)
            groups = _groups_of(u)

            # Skip the rest of a group whose earlier member already failed.
            if cur_group and abort_key in group_aborted:
                _say(update_result.about(u, update_result.SKIPPED,
                                         "group_aborted", group=cur_group))
                continue

            # Inter-container wait when staying inside the same group.
            if cur_group and abort_key == prev_group:
                wait_s = int((groups.get(cur_group) or {}).get("wait_seconds", 0) or 0)
                if wait_s > 0:
                    _wait(wait_s, self)

            # Major-version confirmation gate — auto only (per-container
            # opt-in). A `docksentry.ask-major` label wins over the stored
            # toggle (#42, @LeeNX); no label → stored list as before.
            ask_lab = None
            if auto:
                try:
                    ask_lab = checker.label_bool(
                        checker.get_container_labels(u["name"]), "ask-major")
                except Exception:
                    ask_lab = None
            ask_this = (ask_lab if ask_lab is not None
                        else (auto and u["name"] in _ask_major_list(u)))
            if auto and ask_this:
                is_major, old_ver, new_ver = self._is_major_bump(u, checker)
                if is_major:
                    _store_of(u).add_pending_major(u["name"], {
                        "image": u["image"],
                        "old_version": old_ver,
                        "new_version": new_ver,
                        "compose": {k: u[k] for k in u if k.startswith("compose_")},
                    })
                    major_pending.append((u["name"], old_ver, new_ver, u_host))
                    _say(update_result.about(u, update_result.HELD, "major",
                                             old=old_ver, new=new_ver))
                    prev_group = abort_key
                    continue

            try:
                compose_kwargs = {k: u[k] for k in u if k.startswith("compose_")}
                u_checker = (checker_of or _checker_of)(u)
                if u_checker is None:
                    # A remote entry whose host the registry no longer
                    # knows. Acting on it with the local checker is how
                    # dockmox filled its disk with dock8520's images —
                    # refusing is the only honest move left.
                    _say(update_result.about(u, update_result.FAILED,
                                             "host_gone", host=_host_of(u)))
                    prev_group = abort_key
                    continue
                if not auto:
                    # Pinned or excluded since its pending entry was
                    # written, or by a label (Q16g): the same question the
                    # drain asks, on the checker that would recreate it,
                    # read fresh for every entry.
                    # Not the labels when its netns snapshot already
                    # failed: that read went to the same host and timed
                    # out, and asking it again only adds the label read's
                    # 10 s before the same failure (Q16h). Pins and the
                    # setting need no host.
                    why = self.held_back(
                        host_key(u_host, u["name"]),
                        labels=(u_host, u["name"]) not in snapshot_failed,
                        checker=u_checker)
                    if why is not None:
                        _say(update_result.about(u, update_result.KEPT, why))
                        if held is not None:
                            held[(u_host, u["name"])] = why
                        continue
                if u_host in dead_hosts:
                    # Its host did not answer (F1): nothing is tried,
                    # and the host's one line below names it. No group
                    # abort, no cooldown, no `_last_recreate`: nothing
                    # ran on that host.
                    lost.setdefault(u_host, []).append(u)
                    if on_result is not None:
                        on_result(u, False, clip(dead_hosts[u_host]))
                    continue
                if (u_host, u["name"]) in snapshot_failed:
                    # Its netns snapshot raised: reported, carded and
                    # group-aborted by the except below, as a raising
                    # update is; nothing is recreated.
                    raise snapshot_failed[(u_host, u["name"])]
                # Marked from here to the update's end: the wait for the
                # cooldown (`wait_cooldown`) and the update itself, so the
                # window the UI reads is the one the container is
                # waiting, being pulled and recreated in. `finally`, because a
                # failed update must clear it too — a badge stuck on
                # "updating…" after a rollback would be the same wrong
                # answer in the other direction.
                _u_key = host_key(_host_of(u), u["name"])
                # What a request queued now is told runs (UX6).
                _note_job(self, _u_key, idx + 1, len(updates))
                _tick(u, updates[idx + 1:])
                if marks:
                    self.mark_updating(_u_key, u.get("new_version") or "")
                try:
                    if wait_cooldown and u_host not in waited_hosts:
                        waited_hosts.add(u_host)
                        (getattr(self, "_wait_after_last_recreate", None)
                         or functools.partial(
                             UpdateEngine._wait_after_last_recreate, self)
                         )(u_host, u["name"])
                        # A pin or an exclusion set during the wait holds.
                        # `run_keys` asks again after its wait, labels
                        # included; the batch asks pins and the setting
                        # only (a label changes with a recreate, and
                        # nothing of this container was recreated during
                        # the wait; a first try with labels cost one
                        # inspect more in four matrices). The first
                        # answer above came before up to ten minutes of
                        # cooldown. Asked for every first entry of a host
                        # when `wait_cooldown` is on, whether the wait
                        # really waited or not.
                        _hk = (u_host, u["name"])
                        why = None if auto else self.held_back(
                            host_key(u_host, u["name"]), checker=u_checker)
                        if why is not None:
                            _say(update_result.about(
                                u, update_result.KEPT, why))
                            if held is not None:
                                held[_hk] = why
                            continue
                    success, msg = u_checker.update_container(
                        u["name"], u["image"],
                        netns_name=u.get("netns_name"), **compose_kwargs)
                finally:
                    if marks:
                        self.clear_updating(_u_key)
                _say(update_result.of_update(u, success, msg))

                # Disk pressure, handled where it happens (#2, @famewolf:
                # "It should never get to 'no space left on device' if
                # docksentry is doing its job. It needs to do cleanup on
                # a container by container basis as it updates them.")
                # Two triggers, honestly different in what they can know:
                #
                #  * reactive, any host: an update that just failed on
                #    ENOSPC gets that host's cleanup immediately — the
                #    only signal a remote host's disk gives us at all,
                #    since free space is a filesystem question the Docker
                #    API does not answer;
                #  * proactive, local only: between containers, the local
                #    disk is checked against DISK_WARN_PERCENT — locally
                #    we CAN see it coming. Once per batch: prune walks
                #    every image, and a batch that prunes after every
                #    container spends longer pruning than updating.
                #
                # The grace-hours filter keeps no just-pulled image safe:
                # `until=` goes by the image's build date, so an old image
                # pulled a minute ago is eligible (Docker's documented
                # `until`; not measured here). Within this batch nothing
                # needs guarding: the next entry pulls inside its own
                # `update_container`, after this prune. `_may_prune_local`
                # guards another update on this machine that is between
                # its pull and its run while this batch prunes — another
                # host's batch beside a local one (read from the code;
                # pre-tag audit of 3.0, P22).
                try:
                    # The CLI's own words for a full disk on that host.
                    # Not a refusal because Docksentry's own data
                    # directory is full: that one is local whatever host
                    # the update is for, a prune there frees nothing in
                    # it, and a cleanup backup would go into the full
                    # directory (delta audit over F12). Its sentence
                    # says what to do instead, and never uses these words.
                    if not success and "no space left" in str(msg).lower():
                        _ok, _cmsg = u_checker.cleanup_images()
                        _say(update_result.note(
                            "cleanup_enospc",
                            host=_host_of(u) or "local", message=_cmsg))
                    elif (proactive_cleanup
                          and getattr(self.config, "disk_warn_auto_cleanup", False)
                          and not getattr(self, "_batch_cleaned", False)
                          and _may_prune_local(self, u_host)):
                        # Measurement and cleanup on the SAME machine:
                        # get_disk_usage() reads the local data dir no
                        # matter which checker it hangs off, so the prune
                        # must go to the LOCAL checker too — on the
                        # scheduled per-host path `checker` is a remote
                        # one, and pruning a remote host over a local
                        # reading would be the routing bug all over again.
                        _lc = checker
                        for host in (self.hosts or ()):
                            if getattr(host, "is_local", False):
                                _lc = getattr(host, "checker", None) or checker
                                break
                        _pct, _free, _tot = _lc.get_disk_usage()
                        _thr = int(getattr(self.config, "disk_warn_percent",
                                           85) or 85)
                        if _pct and _pct >= _thr:
                            self._batch_cleaned = True
                            _ok, _cmsg = _lc.cleanup_images()
                            _say(update_result.note(
                                "cleanup_between_updates",
                                pct=_pct, threshold=_thr, message=_cmsg))
                except Exception as _ce:
                    _say(update_result.note("cleanup_attempt_failed",
                                            error=str(_ce)[:120]))
                # No failure card for a container that is only reported:
                # its line says how to update it by hand.
                # From here the outcome is out: a card or a result line
                # that raises is logged, and the except below, which
                # reports a container as failed, is not for it.
                if not getattr(msg, "reported", False):
                    try:
                        _report_result(self, u["name"], u["image"], success,
                                       msg, u.get("source_url", ""))
                    except Exception as _re:        # noqa: BLE001
                        print(f"Result card for {u['name']} could not be "
                              f"sent: {clip(_re)}")
                if on_result is not None:
                    try:
                        on_result(u, success, msg)
                    except Exception as _oe:        # noqa: BLE001
                        print(f"Result line for {u['name']} could not be "
                              f"said: {clip(_oe)}")

                grp = (groups.get(cur_group) or {}) if cur_group else {}
                members = grp.get("containers") or []
                is_head = bool(grp.get("restart_dependents") and members
                               and u["name"] == members[0] and len(members) > 1)
                if success:
                    success_count += 1
                    # Restart-dependents cascade. Members already IN this
                    # batch self-heal via their own update (recreated onto the
                    # head's new name through the netns snapshot above), so
                    # only out-of-batch sidecars need the explicit kick.
                    # A member queued behind a tapped head is out of
                    # batch too (run_keys runs one key per batch) and
                    # gets the kick before its own update — see run_keys.
                    if is_head:
                        deps = [d for d in members[1:]
                                if (u_host, d) not in batch_names]
                        if deps:
                            wait_s = max(int(grp.get("wait_seconds", 30) or 30), 30)
                            _say(update_result.note(
                                "dependents", name=u["name"],
                                text=self._restart_group_dependents(
                                    u["name"], deps, checker,
                                    max_wait=wait_s)))
                elif cur_group and not getattr(msg, "reported", False):
                    # A container that is only reported was not touched: it
                    # aborts nothing and its dependents are not restarted.
                    # Failure aborts the remainder of this group. If the failed
                    # container is a restart_dependents head, its dependents'
                    # namespace was torn down when it stopped and the rollback
                    # only restored the head — kick ALL dependents (incl. the
                    # in-batch ones the group-abort gate would otherwise skip)
                    # so they re-attach to the rolled-back head (#27).
                    group_aborted.add(abort_key)
                    if is_head and not getattr(msg, "untouched", False):
                        wait_s = max(int(grp.get("wait_seconds", 30) or 30), 30)
                        _say(update_result.note(
                            "rollback", name=u["name"],
                            text=self._restart_group_dependents(
                                u["name"], members[1:], checker,
                                max_wait=wait_s)))
            except Exception as e:
                _say(update_result.of_update(u, False, _raised_words(self, u, e),
                                             why="raised"))
                if cur_group:
                    group_aborted.add(abort_key)
                # The same words on the card and the tap's own result:
                # they said the bare errno under a remote container, and
                # the tapper got the batch's line beside it as a second
                # one, as it no longer matched (delta audit over F14).
                _words = _raised_words(self, u, e)
                # Like the success path: a card or a result line that
                # cannot be sent is a log line, not the end of the batch
                # (the containers after this one still run).
                try:
                    _report_result(self, u["name"], u.get("image", "?"),
                                   False, _words, u.get("source_url", ""))
                except Exception as _re:            # noqa: BLE001
                    print(f"Result card for {u['name']} could not be "
                          f"sent: {clip(_re)}")
                if on_result is not None:
                    try:
                        on_result(u, False, _words)
                    except Exception as _oe:        # noqa: BLE001
                        print(f"Result line for {u['name']} could not be "
                              f"said: {clip(_oe)}")
            prev_group = abort_key
            # Remembered past the end of this batch: a single update run
            # right after it (a queued tap) waits what the next entry in
            # here would have waited — see `_wait_after_last_recreate`.
            recreated = getattr(self, "_last_recreate", None)
            if not isinstance(recreated, dict):
                recreated = self._last_recreate = {}
            recreated[u_host] = (u_host, cur_group, u["name"], _now(self))
            # The outcome is shown before the cooldown, which can be
            # minutes.
            _tick(None, updates[idx + 1:])
            self._maybe_cooldown(u["name"], more_remaining=idx < len(updates) - 1,
                                 host=u_host)

        for h, entries in lost.items():
            # One line and one card per host that did not answer (F1),
            # the CLI's words once in the log.
            names = tuple(u["name"] for u in entries)
            err = clip(dead_hosts[h])
            print(f"Host {h or LOCAL_HOST} did not answer during the update, "
                  f"not tried: {', '.join(names)} ({err})")
            _say(update_result.Result(
                kind=update_result.FAILED, host=h, detail=err,
                why="host_dead", params=(("names", names),)))
            from errfmt import human
            # A stand-in `self` without `_t` (see `_report_result`) says it
            # the way the real engine does.
            say = getattr(self, "_t", None) or (
                lambda key, **kw: UpdateEngine._t(self, key, **kw))
            why = say("upd_host_not_tried", detail=human(dead_hosts[h], say))
            if len(entries) == 1:
                # One container: its own card, as before F1.
                _report_result(self, names[0], entries[0].get("image", "?"),
                               False, why, entries[0].get("source_url", ""))
            else:
                _report_result(self, h or LOCAL_HOST, ", ".join(names),
                               False, why)

        _tick(None, [])
        _forget_jobs(self, {_host_of(u) for u in updates})
        return results, success_count, major_pending

    #: Leading glyph → what that line means, for a line that carries no
    #: `update_result.Result` (the batch's own lines do, and are counted
    #: by it). The table is `update_result.GLYPHS`.
    RESULT_GLYPHS = update_result.GLYPHS

    @classmethod
    def count_results(cls, results):
        """`{outcome: n}` for a batch's result lines, zeroes omitted.

        The completion message names every container already, one line
        each — but @LeeNX's screenshot of a lost report (#56) is the
        reminder that those lines can be split across several Telegram
        messages, and then the outcome is spread over all of them. A
        count in the first line means the answer is readable from the
        first message whatever happens to the rest.

        A line that is no container's outcome is not counted, with two
        exceptions: a group head's dependents note and the rollback note
        count by their first glyph, and a ❌ one is a failure of its own
        in the count (the head's rollback that left dependents down is
        the head's failure and the note). A line from the batch is
        counted by its `Result`, any other by its first glyph
        (`update_result.count`).
        """
        return update_result.count(results)

    @classmethod
    def summarize(cls, t, head, results):
        """`head` with the count of each outcome in `results`, in `t`'s
        words: `*Update Result:* 5 updated · 1 failed`. The closing line
        of a batch, and the first line of the scheduled batch's report."""
        counts = cls.count_results(results)
        parts = [t(f"sum_{k}", n=counts[k])
                 for k in ("updated", "failed", "held", "skipped")
                 if counts.get(k)]
        return head + (" " + " · ".join(parts) if parts else "")

    def _enrich_with_source_url(self, updates):
        """Set u['source_url'] on each update via the shared LinkResolver.
        Kept as a thin instance method (not inlined at call sites) because
        the notifier docs point at it and several tests monkeypatch it on
        a bot instance to stub link resolution out."""
        self.link_resolver.enrich_with_source_url(updates)

    def _display_name(self, u, host=True):
        """Format a container name for Telegram messages: `[name](url)`
        when we have a source_url, plain ``code`` otherwise. Used by
        every results-line and notification builder so the same
        container renders consistently across "Updates Available",
        "Auto-update complete", "Update Result", history etc.

        `host=False` leaves the `@host` marker off — for a message whose
        heading already names the one host it is about (UX2).
        """
        if not host:
            u = dict(u, host=None) if isinstance(u, dict) else u
        url = u.get("source_url") if isinstance(u, dict) else None
        # With several hosts managed (#7), say WHICH one — otherwise two
        # boxes both running `nginx` produce identical lines. Only remote
        # hosts get the marker (`result_render.name_md`).
        host = u.get("host") if isinstance(u, dict) else None
        return result_render.name_md(u["name"], host, url)

    @staticmethod
    def _version_badge(u):
        """A ` 🔖 v_old → v_new` suffix for the "Updates Available" line when
        version info is known (#44, @LeeNX): the arrow when both old and new
        differ, otherwise whichever single version we have. Empty when none —
        many images don't set `org.opencontainers.image.version`."""
        old = (u.get("old_version") or "").strip()
        new = (u.get("new_version") or "").strip()
        if old and new and old != new:
            return f" 🔖 v{old} → v{new}"
        v = old or new
        return f" 🔖 v{v}" if v else ""
