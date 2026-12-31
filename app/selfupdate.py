"""Updating Docksentry itself — front-end-neutral (#63).

Pulling a target image and recreating our own container: resolving which
version is meant, checking whether it actually changed, writing the
marker the next boot reads, building the helper script that performs the
swap from outside, and recording it in the history. None of that is
Telegram's. It lived on the Telegram bot all the same, which is why
Discord's /selfupdate could only be run by reaching into that instance —
and why, once run, it reported to Telegram and told the person who
started it nothing at all (#63, @NotRetarded).

Fifth step of the core extraction agreed on 2026-08-20, and the largest:
these eleven functions were 486 lines of the Telegram bot.

`ctx` is what the caller supplies, and the contract is exactly four
names — measured, not guessed:

    ctx.t(key, **kw)            the translated text
    ctx.send_message(text)      where the report goes
    ctx.config                  the settings
    ctx._swap_in_flight         set right before the helper is launched
                                (and taken down if it does not start or
                                does not stop us — Q16i),
                                so the caller knows not to release the
                                lock on a process about to be replaced

The Telegram bot passes itself and behaves exactly as before. Anything
that can answer those five names can drive a self-update — which is the
point: the front end supplies the voice, the core does the work.

This step moves the machinery only. The queue-and-lock coordination
(`_handle_selfupdate`, `_run_queued_selfupdate`) is still on the bot; it
follows next, and that is when Discord stops borrowing.
"""

import json
import os
import re
import shlex
import subprocess
import threading
import types

import changelog

#: Set by main.py's SIGTERM/SIGINT handler, first thing it does: this
#: process is being stopped. `swap` asks it before it gives the update
#: lock back on any way out, so nothing starts in a shutdown that is
#: already under way. Until the follow-up of Q16i `swap` read the exit
#: marker instead, and only after the 30-second wait: a launch that hung
#: while the helper was stopping us released the lock and kicked the
#: drainer, and a marker that could not be read held the lock for the
#: life of the process (measured on 3d3e681). The marker stays what the
#: next boot reads; the event is what this process knows. Since the
#: review of 3999b85 also right after the helper pull: a stop that began
#: there launches no helper, and a pull that failed under it no longer
#: gives the lock back. Since the third review of these edge cases the
#: engine asks it too, at its door (`claim_update`, `release_update`,
#: `kick_drain`), and `start` before it takes the lock: nothing claims
#: the lock, and nothing drains the queue, once the stop has begun.
stopping = threading.Event()

#: Held while `run_queued` reads the queued self-update, decides and takes
#: it off. The two last hosts giving back at the same moment both read
#: it, both found every host free and both started it; the one that lost
#: found the lock taken and queued it again with nobody left to hand it
#: on (P1 review, 3 of 12000 runs of two threads on c896381).
_TAKE = threading.Lock()

class Context:
    """What a self-update needs from whoever drives it, in one object.

    Assembled once in main.py and shared by both front ends, so neither
    has to reach through the other to start one. Eight names, and the
    decoupling test counts them out of this module rather than trusting
    the list:

        t / send_message      what it says, and where that goes
        tell                  what every channel hears
        config                the settings
        _update_lock          the mutex every update flow shares
        _queued_selfupdate    what waits behind a running batch
        _swap_in_flight       set right before the helper is launched,
                              down again when the swap does not happen
        engine                the update queue's owner: its drainer is
                              kicked after `start` gives the lock back,
                              and the queue is named and dropped once
                              the helper has started (Q16h, Q16i). Both contexts that drive a
                              self-update carry it already (this one and
                              the Telegram bot); one without it (None)
                              leaves the queue alone.

    `send_message` goes through the all-channel seam, not through
    Telegram. That is the fix for the half of this that was a bug: of the
    thirteen reports in here, exactly ONE was ever given a second
    recipient — "update found, restarting", fanned out by hand for #19.
    "Already up to date", "pull failed", every refusal: Telegram only. So
    a /selfupdate started from Discord answered "started" and then went
    silent, which is what @NotRetarded reported (#63). Reported by the
    seam, all thirteen reach every channel that is switched on.

    Translation is resolved per call from `config.language` rather than
    held: /lang changes that setting at runtime, and a translator cached
    here would keep answering in the old language. It also means nothing
    has to write a new translator onto anybody.
    """

    def __init__(self, engine, config, say, log=print, reply=None):
        self.engine = engine
        self.config = config
        #: The all-channel seam — for the EVENTS: "an update was found,
        #: restarting". Those concern everyone watching, whichever front
        #: end started the update.
        self._say = say
        #: Where a REPLY goes: back to whoever asked. Supplied by the
        #: front end that started this run; absent for the scheduled path,
        #: which has no asker and falls back to the seam.
        #:
        #: The split matters. Routing every report through the seam made
        #: /selfupdate answer in Telegram AND Discord for one command —
        #: fourteen messages, all channels, for a question one person
        #: asked. Routing none of them through it is how a Discord
        #: /selfupdate went silent (@NotRetarded, #63). A reply belongs to
        #: the asker; an event belongs to everyone.
        self._reply = reply or say
        self.log = log
        #: Asked before every answer and event: true where the log is all
        #: there is to read them in (no Telegram), so they are printed as
        #: well. main.py sets it on the one shared context; without it
        #: nothing is printed. It lives here, not in the front end, because
        #: a self-update that queued behind a batch runs later in this
        #: shared context, long after the press that asked for it (#43).
        self.mirror_to_log = None

    def _mirror(self, text):
        try:
            if self.mirror_to_log and self.mirror_to_log():
                print(f"Self-update: {text}")
        except Exception:                                   # noqa: BLE001
            pass

    @property
    def t(self):
        from i18n import get_translator
        return get_translator(getattr(self.config, "language", "en") or "en")

    def send_message(self, text, **kw):
        """Answer the person who started this. `kw` is swallowed: a
        keyboard is Telegram's alone and nothing in here sends one."""
        self._mirror(text)
        self._reply(text)

    def tell(self, text, skip=()):
        """An event everyone watching should see, whoever started it —
        minus any channel in `skip`, for the one case where the event
        itself is the thing being kept private (#63)."""
        self._mirror(text)
        self._say(text, skip=skip)

    def with_reply(self, reply):
        """A copy of this context whose replies go back to `reply`.

        The two front ends share ONE context (main.py builds it), so the
        asker cannot live on it — it belongs to the run. A front end that
        starts a self-update hands its own sender in here; the events
        still go to the shared seam either way.
        """
        if reply is None:
            return self
        import copy as _copy
        clone = _copy.copy(self)
        clone._reply = reply
        return clone

    @property
    def _update_lock(self):
        return self.engine._update_lock

    @property
    def _queued_selfupdate(self):
        return self.engine._queued_selfupdate

    @_queued_selfupdate.setter
    def _queued_selfupdate(self, value):
        self.engine._queued_selfupdate = value

    @property
    def _swap_in_flight(self):
        return self.engine._swap_in_flight

    @_swap_in_flight.setter
    def _swap_in_flight(self, value):
        self.engine._swap_in_flight = value


def start(ctx, target=None, reply=None, reply_to=None):
    """Pull a target image and recreate own container.

    Coordinates with every other update flow via `_update_lock`:
    - Lock held (a container batch is running): the self-update is
      QUEUED and runs automatically when the batch finishes — a
      restart mid-batch aborted the running updates (#2, @famewolf)
      and could have orphaned a container mid-recreate.
    - Lock free: held for the whole self-update, so no batch can
      start while the swap is in flight. Released on every no-update
      path; deliberately kept once the helper is launched (this
      process is about to be stopped).

    Args:
        target: optional version override:
            None       → whatever tag the container currently runs (usually :latest)
            "previous" → last released version older than the running one
            "X.Y.Z"    → a specific semver tag
    """
    # `with_reply` when the caller handed a real Context; the Telegram bot
    # doubles as its own context on installs where main.py never wired one
    # (tests, embedders), and it answers in Telegram either way.
    _wr = getattr(ctx, "with_reply", None)
    if reply is not None and _wr is not None:
        ctx = _wr(reply)
    if _being_stopped():
        # Nothing starts in a shutdown — this lock is the one door besides
        # `UpdateEngine.claim_update`, which says no just the same. Until
        # the third review of these edge cases a /selfupdate (or one
        # queued behind a batch that ended in the stop) pulled our image
        # first and only then found out (measured on 73505a7). Its own
        # sentence since the fourth review: nothing was pulled and no
        # helper was involved, so "the helper did not start" was wrong.
        ctx.send_message(ctx.t("selfupdate_refused_stopping"))
        return
    if not ctx._update_lock.acquire(blocking=False):
        # The route rides along: a self-update that waits half an hour
        # behind a container batch is still the one that was asked for
        # privately. Second slot only when there IS one, so an ordinary
        # queued self-update stays the tuple every caller already knows.
        ctx._queued_selfupdate = (target, reply_to) if reply_to else (target,)
        ctx.send_message(ctx.t("selfupdate_queued"))
        # The last release may have come between the failed claim and
        # the line above: it found nothing queued, and nothing else would
        # start this (F4, A02 — measured with the release put into that
        # moment). `run_queued` takes it off once, whoever gets there.
        try:
            free = not ctx._update_lock.locked()
        except Exception:                                   # noqa: BLE001
            free = False
        if free:
            _hand_on(ctx)
        return
    try:
        run(ctx, target, reply_to=reply_to)
    finally:
        # Nothing in here may stop the release. This block raised
        # once — `_swap_in_flight` had been orphaned out of
        # UpdateEngine.__init__ by an unrelated edit, so reading it
        # threw AttributeError *before* release() was reached, and
        # the update lock stayed held for the life of the process.
        # Every later update on that instance answered "an update is
        # already running" and queued behind a batch that had
        # finished 40 minutes earlier. One attribute wedged the whole
        # machine, silently.
        try:
            swap = bool(getattr(ctx, "_swap_in_flight", False))
        except Exception:
            swap = False
        if not swap and _being_stopped():
            # A way out of `run` before any swap (our pull failed, nothing
            # new, an error) while this process is being stopped: the lock
            # stays with it, or the drainer starts a queued update in the
            # shutdown. Review of 66de4bb, measured: a stop during the
            # pull of our own image, the pull failed, and a queued
            # `web @nas` ran. A reboot lands there most likely — the pull
            # waits up to 300 s, and the daemon going down fails it.
            print("Self-update: this process is being stopped — keeping "
                  "the update lock")
            _drop_queue(ctx, "update_queue_dropped_stopping")
        elif not swap:
            ctx._update_lock.release()
            _kick_queue(ctx)


def _kick_queue(ctx):
    """Start the engine's drainer after `start` gave its lock back.

    `start` releases by hand (its claim outlives it once the helper
    runs), so its release kicked nothing: a self-update that found
    nothing left whatever had queued during it to the next sweep — the
    Telegram poll loop, or the scheduler's tick 30 to 60 s later, and on
    an install without Telegram only the latter (Q16h, measured on
    f6824c8). Also after a swap that did not happen (Q16i): its queue is
    still there. Not after a swap under way: the lock stays held then,
    and the queue was named and dropped once the helper had started
    (`swap`). Never raises — this runs in `start`'s `finally`.

    A cleanup queued during it is kicked here too (C1, second review:
    a /cleanup during a direct /selfupdate that found nothing new
    answered "queued", and its gate never started).

    And first a self-update queued during this one (F4, A02): this
    release went around `release_update`, so nothing handed it on, and
    a second /selfupdate during one that found nothing new stayed queued
    with the lock free (measured on a5b226e).
    """
    try:
        engine = ctx.engine
        if engine is not None:
            _hand_on(ctx)
            engine.kick_drain()
            kick_cleanup = getattr(engine, "kick_cleanup", None)
            if kick_cleanup is not None:
                kick_cleanup()
    except Exception as e:                                  # noqa: BLE001
        print(f"Queue drain after the self-update could not start: {e}")


def _hand_on(ctx):
    """Start a self-update that waits in the queue, if the lock is free
    (`run_queued`), in the context the engine hands it on with — the one
    main.py shares, whose replies reach every channel, as a release's
    hand-over does — or in `ctx` where none is wired. Never raises."""
    try:
        run_queued(getattr(getattr(ctx, "engine", None), "selfupdate_ctx",
                           None) or ctx)
    except Exception as e:                                  # noqa: BLE001
        print(f"Queued self-update hand-over failed: {e}")


def _drop_queue(ctx, key=None):
    """Name and drop the update queue once the helper has started (see
    `UpdateEngine.drop_queue_for_swap`), or with `key`'s words when the
    process is being stopped instead. Never raises."""
    try:
        engine = ctx.engine
        if engine is not None:
            if key is None:
                engine.drop_queue_for_swap()
            else:
                engine.drop_queue_for_swap(key)
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not drop the update queue before the swap: {e}")


def run_queued(ctx):
    """Run a self-update that was queued behind a container batch.
    Called by every update flow right after it releases the lock;
    no-op when nothing is queued. Never raises (a queue hiccup must
    not mask the batch result it runs after).

    Per-container update FAILURES don't stop the queued run: they are
    normal batch results — reported, rolled back / left in place —
    and a Docksentry restart can't make them worse. But when we're
    called during an exception unwind (the batch flow itself crashed,
    state unknown, error not yet reported), restarting on top of that
    would be reckless and could kill the process before the error
    message ever goes out — so the queued self-update is CANCELLED
    with an honest message instead (#2 follow-up, @famewolf)."""
    if ctx._queued_selfupdate is None:
        return
    import sys as _sys
    # Read, decide and take it off in one step (`_TAKE`); what it says
    # and the start come after, outside it.
    with _TAKE:
        q = ctx._queued_selfupdate
        if q is None:
            return
        # A crash cancels it whoever else is still updating: asked after
        # the "another host is busy" return below, a crash on nas while
        # local still ran left it queued, and local's ordinary release
        # started it on top of the crash (P1 review, measured on 0351e8f).
        crashed = _sys.exc_info()[0] is not None
        if crashed:
            ctx._queued_selfupdate = None
        else:
            # Another host is still updating (P1): this release gave back
            # one host, not the lock. The self-update takes every host, so
            # it waits for the last one; that release calls this again.
            # Taken off here, it said "starting the queued self-update" and
            # then "queued" again. Not in a stop: the stop keeps the lock
            # whoever releases, and the queued self-update is to hear
            # there that it does not happen.
            try:
                busy = ctx._update_lock.locked() and not _being_stopped()
            except Exception:                               # noqa: BLE001
                busy = False
            if busy:
                return
            ctx._queued_selfupdate = None
    if crashed:
        try:
            ctx.send_message(ctx.t("selfupdate_queue_cancelled"))
        except Exception:
            pass
        return
    try:
        # In a stop `start` says no at once, so "starting the queued
        # self-update" is not said first: the two lines contradicted each
        # other on every channel (fourth review, measured on 2a41a6f).
        if not _being_stopped():
            ctx.send_message(ctx.t("selfupdate_dequeued"))
        start(ctx, q[0], reply_to=(q[1] if len(q) > 1 else None))
    except Exception as e:
        print(f"Queued selfupdate error: {e}")


#: How long the inspect of our own image after the pull may take.
INSPECT_TIMEOUT = 30


def pull_timeout_of(config):
    """The seconds a pull of our own image may take: PULL_TIMEOUT, like
    every other pull (it was a fixed 300 s here). 1800 where the config
    has none."""
    try:
        return float(getattr(config, "pull_timeout", None) or 1800)
    except (TypeError, ValueError):
        return 1800.0


def run(ctx, target=None, reply_to=None):
    """Body of _handle_selfupdate; only ever called with the update
    lock held (see wrapper above)."""
    # Resolve our own container robustly — handles hosts where $HOSTNAME
    # isn't a directly inspect-resolvable reference (e.g. QNAP Container
    # Station reports "no such object" for it; #41, @NotRetarded).
    from update_checker import UpdateChecker as _UC
    import container_backend
    # This one is what we are rebuilt from, so no replaced characters.
    with container_backend.strict_bytes():
        config = _UC.inspect_self()
    if not config:
        ctx.send_message(ctx.t("selfupdate_failed_container"))
        return
    own_name = config["Name"].lstrip("/")
    # A helper still watches the version the last self-update brought
    # (F8): a second one would remove it in `_prepare_helper` — no
    # verdict, no rollback, and its own swap then clears the `_old` the
    # first one kept (F8 review). Not until that watch is over. Asked
    # through the local backend, as /restart asks (`helper_running`).
    if helper_watching(ctx.config, own_name):
        print("Selfupdate: not started — a self-update helper still "
              "watches the new version")
        ctx.send_message(ctx.t("selfupdate_helper_watching"))
        return
    if settling_now():
        print("Selfupdate: not started — this version still watches "
              "itself after a self-update whose watch a restart cut off")
        ctx.send_message(ctx.t("selfupdate_helper_watching"))
        return
    if old_beside_running(_local_run(), own_name):
        print(f"Selfupdate: not started — I run as {own_name} beside "
              f"{own_name[:-4]}, which runs too")
        ctx.send_message(ctx.t("selfupdate_beside_running",
                               old=own_name, name=own_name[:-4]))
        return
    current_image = config["Config"]["Image"]
    own_image, err = resolve_target(ctx, current_image, target)
    if err:
        ctx.send_message(err)
        return

    # Get current image info
    old_created = config.get("Created", "")[:10]
    old_id_short = config["Image"][:19]

    ctx.send_message(
        ctx.t("selfupdate_checking", image=own_image) + "\n"
        + ctx.t("selfupdate_current_version", date=old_created) + "\n"
        + ctx.t("selfupdate_image_id", id=old_id_short)
    )

    # Pull latest
    # The same PULL_TIMEOUT as every other pull; a timeout is said, not
    # raised (it ended in a traceback with the answer "checking" and
    # nothing more).
    pull_timeout = pull_timeout_of(ctx.config)
    try:
        pull = subprocess.run(
            ["docker", "pull", own_image],
            capture_output=True, text=True, errors="replace",
            timeout=pull_timeout
        )
    except subprocess.TimeoutExpired:
        ctx.send_message(ctx.t("selfupdate_failed_pull", error=(
            f"docker pull {own_image} did not finish within "
            f"{pull_timeout:g} s (PULL_TIMEOUT)")))
        return
    except OSError as e:
        ctx.send_message(ctx.t("selfupdate_failed_pull",
                               error=str(e)[:200]))
        return
    if pull.returncode != 0:
        msg = ctx.t("selfupdate_failed_pull", error=pull.stderr[:200])
        # "pull access denied" is the daemon's one answer for two very
        # different situations, and Docker's own words fit neither well:
        # an image built here has nothing to pull from, and a private
        # registry simply wants credentials. Naming one of them would be
        # a confident guess; naming both is the honest help — whoever
        # reads it knows which of the two they are.
        _low = (pull.stderr or "").lower()
        if "access denied" in _low or "repository does not exist" in _low:
            msg += "\n" + ctx.t("selfupdate_pull_denied_hint", image=own_image)
        ctx.send_message(msg)
        return

    # Check if image actually changed
    try:
        new_inspect = subprocess.run(
            ["docker", "inspect", "--format", "{{.Id}}||{{.Created}}",
             own_image],
            capture_output=True, text=True, errors="replace",
            timeout=INSPECT_TIMEOUT
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        ctx.send_message(ctx.t("selfupdate_failed", error=(
            f"docker inspect {own_image} gave no answer: "
            f"{str(e)[:150]}")))
        return
    parts = new_inspect.stdout.strip().split("||")
    new_id = parts[0]
    new_created = parts[1][:10] if len(parts) > 1 else "?"
    old_id = config["Image"]
    # No id is no answer, not a different image (see the automatic path).
    if new_inspect.returncode != 0 or not new_id:
        ctx.send_message(ctx.t("selfupdate_failed", error=(
            (new_inspect.stderr or "").strip()
            or f"docker inspect {own_image} returned "
               f"{new_inspect.returncode}")[:200]))
        return

    # The Podman CLI writes an id bare where Docker writes `sha256:…`:
    # compared as they come, the same image read as a different one.
    if canon_image_id(new_id) == canon_image_id(old_id):
        # Same image bits — but if the user explicitly asked to rejoin a
        # rolling tag (`/selfupdate latest`/`stable`) while the container
        # runs a DIFFERENT tag (e.g. a pinned :1.19.0 whose digest equals
        # :latest right now), force a re-tag recreate so the container's
        # image reference actually becomes the moving tag and future
        # updates track it again (#2, @famewolf).
        if should_retag_moving(ctx, target, current_image, own_image):
            ctx.send_message(ctx.t("selfupdate_retag",
                                     old=current_image, new=own_image))
            save_history(ctx, own_name, own_image,
                         old_created, new_created,
                         own_id=config.get("Id") or "",
                 no_helper_log=no_data_mount(ctx, config))
            swap(ctx, config, own_name, own_image, reply_to=reply_to)
            return
        # Up to date for the CURRENT image tag. But if the user ran a
        # plain /selfupdate while the container is on a fixed version
        # tag (e.g. :1.19.0) and a newer release exists, plain "up to
        # date" is misleading — they're stuck on an old version that
        # can't self-update past itctx. Guide them. Reported by
        # @famewolf in #2 (his host was stuck on :1.19.0, still hit by
        # the pre-v1.22.0 config-loss bug, with no obvious way out).
        if target is None and ":" in current_image:
            import re
            tag = current_image.rsplit(":", 1)[1]
            m = re.match(r"^(\d+)\.(\d+)\.(\d+)$", tag)
            if m:
                cur_v = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
                latest_v = latest_released_version(ctx)
                if latest_v and latest_v > cur_v:
                    latest_str = ".".join(str(x) for x in latest_v)
                    ctx.send_message(ctx.t(
                        "selfupdate_old_tag", current=tag, latest=latest_str))
                    return
        ctx.send_message(ctx.t("selfupdate_up_to_date"))
        return

    # Never backwards by accident. `/selfupdate`, `latest`, `stable` and
    # the Web UI button swap onto whatever the tag holds now, and a
    # rolling tag that moved to an older release (a 2.19.x hotfix tagged
    # after 3.0.0, measured) took the install back as "New image found".
    # Asked for by a version or `previous`, it is a step back on purpose
    # and says so. An image with no version label is taken as before.
    older = older_than_running(own_image)
    going_back = ""
    if older is None:
        # The label could not be read, so nobody knows whether this image
        # is older: not the case of an image without one. A version named
        # by hand is a step back on purpose and goes on; the rest does
        # not swap onto an image that may be older.
        if not asked_for_version(target):
            print(f"Selfupdate: not applied — the version label of "
                  f"{own_image} could not be read (the daemon gave no "
                  f"answer), so it is not known whether it is older than "
                  f"the running version.")
            ctx.send_message(ctx.t("selfupdate_label_unreadable",
                                   image=own_image))
            return
        older = ""
    if older:
        if asked_for_version(target):
            going_back = older
        else:
            # Where the log is mirrored, the answer below is printed
            # there already; a second line in other words is noise.
            try:
                _mirror = getattr(ctx, "mirror_to_log", None)
                _mirrored = bool(_mirror and _mirror())
            except Exception:                               # noqa: BLE001
                _mirrored = False
            if not _mirrored:
                print(not_backwards_line(own_image, older, ctx.config))
            from version import VERSION as _running
            ctx.send_message(ctx.t(
                "selfupdate_not_backwards", image=own_image, older=older,
                running=_running,
                back=way_back(ctx.config, own_image, older)))
            return

    new_id_short = new_id[:19]
    if going_back:
        from version import VERSION as _running
        _head = ctx.t("selfupdate_going_back", old=f"v{_running}",
                      new=f"v{going_back}") + "\n"
    else:
        _head = ctx.t("selfupdate_found") + "\n" + version_line(
            ctx, own_image)
    msg = (
        _head
        + ctx.t("selfupdate_dates", new=new_created, old=old_created) + "\n"
        + ctx.t("selfupdate_ids", old=old_id_short, new=new_id_short) + "\n"
        + ctx.t("selfupdate_releases_link") + "\n\n"
        + ctx.t("selfupdate_restarting")
    )
    # An EVENT, not a reply: Docksentry is about to restart itself, which
    # everyone watching wants to know regardless of who asked. This is one
    # of exactly two messages the pre-extraction code fanned out by hand
    # (#19); the other is the scheduled path's equivalent below.
    # …except in the Discord channel when the request was private: the
    # restart notice would publish exactly what the ephemeral answer was
    # hiding, and that would make the boot-side fix pointless (#63).
    from notifier import DISCORD_CHANNELS
    ctx.tell(msg, skip=DISCORD_CHANNELS if reply_to else ())

    # Record in history BEFORE _do_selfupdate kills us — otherwise the
    # entry never gets written (#13).
    save_history(ctx, own_name, own_image, old_created, new_created,
                 own_id=config.get("Id") or "",
                 no_helper_log=no_data_mount(ctx, config))
    swap(ctx, config, own_name, own_image, reply_to=reply_to)


#: What `/selfupdate <target>` takes as a version: X.Y.Z, or X.Y.Z-beta.N.
VERSION_TARGET = r"^\d+\.\d+\.\d+(?:-beta\.\d+)?$"


def image_base(image):
    """`image` without its tag or digest: "registry:5000/owner/repo".
    The tag is what follows the last colon of the last path part; a
    `@sha256:…` pin is cut off first."""
    ref = str(image or "").split("@", 1)[0]
    head, slash, last = ref.rpartition("/")
    if ":" in last:
        last = last.rsplit(":", 1)[0]
    return head + slash + last


def asked_for_version(target):
    """True when the person named where to go: a version, or `previous`
    (which is one version and nothing but "back"). `latest` and `stable`
    are rolling tags, not versions: they follow wherever the registry
    points them, and never take anybody backwards on their own."""
    return bool(target) and str(target).strip().lower() not in (
        "latest", "stable")


def resolve_target(ctx, current_image, target):
    """Resolve `target` into a fully-qualified image ref to pull.
    Returns (image_ref, error_msg); error_msg is None on success.

    Accepted targets:
        None         → whatever tag the container currently runs
        "latest"     → <base>:latest  (v1.23.4)
        "stable"     → <base>:stable   (v1.23.4)
        "previous"   → last released version older than the running one
        "X.Y.Z"      → a specific semver tag
        "X.Y.Z-beta.N" → a beta tag, exactly that form (a beta tester
                       has no other way back)
    """
    if not target:
        return current_image, None

    # "registry/owner/repo" from current_image: the tag is only what
    # follows the last colon of the LAST path part, and a digest pin is
    # cut off first. A colon earlier is a registry port: with
    # localhost:5000/docksentry and "latest" this made `localhost:latest`
    # (measured), and a pin `repo@sha256:…` made `repo@sha256:latest`.
    base = image_base(current_image)

    # Moving tags: let the user jump from a pinned :X.Y.Z back onto
    # the rolling :latest / :stable line. Reported by @famewolf in #2
    # — his host was stuck on :1.19.0 and `/selfupdate latest` was
    # rejected, so there was no in-band way to rejoin latest.
    if target.lower() in ("latest", "stable"):
        return f"{base}:{target.lower()}", None

    if target.lower() == "previous":
        # Walk the upstream CHANGELOG for the latest version older
        # than what's currently running — gives the user a one-step
        # rollback target without having to look up version numbers.
        from version import VERSION
        ok, content = changelog.fetch()
        if not ok:
            return None, ctx.t("selfupdate_previous_fetch_failed", error=content)
        import re
        pat = re.compile(r"^## \[(\d+)\.(\d+)\.(\d+)\]", re.MULTILINE)
        # Releases only (the pattern takes no `-beta.N`), compared with
        # the changelog's key, which ranks a beta below its own release.
        # Splitting VERSION on dots threw on "0-beta" and fell back to
        # (0,0,0), so on every beta `previous` found nothing older —
        # measured with 3.0.0-beta.1 and 2.20.0-beta.2 on 34331b5.
        cur = changelog.version_key(VERSION)
        best = None
        for m in pat.finditer(content):
            v = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if (changelog.version_key("%d.%d.%d" % v) < cur
                    and (best is None or v > best)):
                best = v
        if not best:
            return None, ctx.t("selfupdate_previous_none", current=VERSION)
        target = f"{best[0]}.{best[1]}.{best[2]}"

    # Validate the resolved target is a clean semver — refuses
    # weird input ("1.2", "1.2.3-rc1") to avoid pulling a tag that the
    # helper container can't actually find. `-beta.N` is the one
    # prerelease form there is a tag for.
    import re as _re
    if not _re.match(VERSION_TARGET, target):
        return None, ctx.t("selfupdate_invalid_version", version=target)
    return f"{base}:{target}", None


def latest_released_version(ctx):
    """Return the highest version in the upstream CHANGELOG as a
    (major, minor, patch) tuple, or None if it can't be fetched or
    parsed. Used to warn a user pinned to an old :X.Y.Z image tag
    that a newer release exists (#2)."""
    ok, content = changelog.fetch()
    if not ok:
        return None
    import re
    best = None
    for m in re.finditer(r"^## \[(\d+)\.(\d+)\.(\d+)\]", content, re.MULTILINE):
        v = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if best is None or v > best:
            best = v
    return best


def should_retag_moving(ctx, target, current_image, own_image):
    """True when the user explicitly asked to move onto a ROLLING tag
    (`latest`/`stable`) and the container is currently on a DIFFERENT
    tag — so even when the pulled digest is unchanged we should recreate
    to actually adopt the moving tag. Closes the SET/UNSET asymmetry:
    `/selfupdate <version>` can pin a tag, but returning to `:latest`
    used to require editing compose on the host because a same-digest
    result short-circuited to "up to date" (#2, @famewolf). False when
    already on that tag — no pointless recreate."""
    return target in ("latest", "stable") and own_image != current_image


def version_line(ctx, target_image):
    """The `v_old → v_new` line for self-update messages (#41 follow-up).
    Old = the running VERSION; new = the target image's
    org.opencontainers.image.version label. Returns "" (line omitted)
    when the new version can't be read — e.g. a pre-label image — so we
    never show a half-blank `v1.33.1 → v?` line."""
    from version import VERSION as _cur
    from update_checker import UpdateChecker as _UC
    new_ver = _UC.image_version_label(target_image)
    if not new_ver:
        return ""
    return ctx.t("selfupdate_versions", old=f"v{_cur}", new=f"v{new_ver}") + "\n"


def older_than_running(image):
    """The version label of `image` when it ranks below the running
    version, else "". None when the label could not be read (the daemon
    gave no answer): that is not an image without one.

    For the automatic self-update, which swaps onto whatever its tag now
    points at: a rolling tag moved backwards would take every install on
    it back with no one asking. An image without a label, or with one
    that is no version, is not called older — there is nothing to
    compare, and the self-update has always taken those.
    """
    from version import VERSION as _cur
    from update_checker import UpdateChecker as _UC, UnreadableLabel
    new_ver = _UC.image_version_label(image)
    if isinstance(new_ver, UnreadableLabel):
        return None
    new_key = changelog.version_key(new_ver)
    if not new_ver or new_key == changelog.version_key(""):
        return ""
    return new_ver if new_key < changelog.version_key(_cur) else ""


def not_backwards_line(image, older, config=None):
    """The log line for an automatic self-update that `older_than_running`
    stopped, with the way back for whoever does want it."""
    from version import VERSION as _cur
    # The compose tag is named either way: this line is logged on
    # installs whose only door to a self-update is the Web UI button,
    # where no chat command exists.
    compose = f"the image tag :{older} in your compose file"
    import channels
    chat = config is None or channels.has_chat_command(config)
    back = (f"/selfupdate {older} in Telegram or Discord, or {compose}"
            if chat and re.match(VERSION_TARGET, older) else compose)
    return (f"Selfupdate check: NOT applied — {image} now holds v{older}, "
            f"older than the running v{_cur}. To go back on purpose: {back}")


def way_back(config, image, older):
    """How to go back to `older` on purpose, language-neutral (it goes
    into a translated sentence): the command where there is a chat to
    type it in and `older` is a form the command takes, else the image
    line for the compose file."""
    import channels
    if channels.has_chat_command(config) and re.match(VERSION_TARGET, older):
        return f"`/selfupdate {older}`"
    return f"compose: `image: {image_base(image)}:{older}`"


def age_hold(config, name, labels, created):
    """`(days_old, required)` when the automatic self-update must wait
    for MIN_IMAGE_AGE_DAYS (or `docksentry.min-age` in `labels`, the
    labels of our own container), else None. The one rule is the
    engine's `_age_decision`; `created` is the pulled image's build
    date."""
    from update_engine import UpdateEngine
    return UpdateEngine._age_decision(
        types.SimpleNamespace(config=config),
        {"name": name, "new_created": created},
        types.SimpleNamespace(get_container_labels=lambda n: labels or {}))


def save_history(ctx, container_name, image, old_created, new_created,
                 own_id="", no_helper_log=False):
    """Record a Docksentry self-update in update_history.json so it
    shows up in /history and the Web UI history page alongside
    regular container updates. Reported missing by @famewolf in #13.

    Written BEFORE the helper container restarts us (since we won't
    be alive to write after). Detail uses the same date-arrow format
    as regular container updates so the Web UI doesn't need special
    rendering. success=True is assumed; when `swap` knows the swap did
    not happen (the helper could not be pulled, did not start, or did
    not stop us), `_forget_records` marks this row failed. A launch that
    timed out leaves it as it is — whether the helper started is not
    known there.

    We know the OLD version (from `version.VERSION`) at this point
    but NOT the NEW version (the new image is pulled but our
    process hasn't restarted yet). Write `v{old} → ?` as a
    placeholder; `fill_in_version`, called on the next start, patches
    the `?` with the freshly-booted process's VERSION (#22).

    `own_id` is the id of the container that writes the row. A start
    that finds its own id in a row still open knows it is the version
    that wrote it, so the swap did not happen (`fill_in_version`).
    `no_helper_log`: the helper gets no data directory (none is mounted
    at ours), so nothing it did will be in a log; a start that finds no
    helper then does not read that as a swap that did not happen."""
    from datetime import datetime as _dt
    from version import VERSION as _CUR_VERSION
    entry = {
        "timestamp": _dt.now().strftime("%Y-%m-%d %H:%M:%S"),
        "container": container_name,
        "image": image,
        "success": True,
        "detail": f"🗓️ {old_created} → {new_created} (selfupdate v{_CUR_VERSION} → ?)",
    }
    if own_id:
        entry["container_id"] = str(own_id)
    if no_helper_log:
        entry["helper_log"] = False
    try:
        # The one writer of the history, under its lock and its cap.
        from container_store import append_history
        append_history(ctx.config.history_file, entry)
    except OSError as e:
        print(f"Failed to record selfupdate history: {e}")


#: The entrypoint 2.17.10 and 2.18.0-beta.27 shipped. Nothing else in
#: any Docksentry image has ever set one, so a container asking for this
#: path is a container those two versions created.
LEGACY_INIT = "/sbin/tini"


def _forget_legacy_entrypoint(config, image_defaults):
    """Drop a pinned `/sbin/tini` entrypoint the target image does not want.

    Returns `config` unchanged in every other case, including when the
    image really does declare that entrypoint — then it is not a leftover
    and the container should keep matching it.
    """
    cfg = (config or {}).get("Config") or {}
    have = cfg.get("Entrypoint") or []
    wants = (image_defaults or {}).get("Entrypoint") or []
    if not have or have[0] != LEGACY_INIT or (wants and wants[0] == LEGACY_INIT):
        return config
    import copy
    out = copy.deepcopy(config)
    out["Config"]["Entrypoint"] = list(wants) if wants else None
    return out


def _prepare_helper(ctx, config, own_name, own_image, reply_to=None):
    """What `swap` builds before the helper's pull: our own inspect
    `config` (a pinned legacy entrypoint dropped), the helper's name
    and the script it runs; a leftover helper of that name is
    removed. Raises whatever those steps raise — `swap` takes its
    records back then. `reply_to` is who asked in private (#63); a
    rollback note carries it to the start rolled back to."""
    # Rebuild run command from inspect. Single source of truth via
    # UpdateChecker._build_run_args so the self-update path stays
    # in sync with the regular container-update path (#27): same
    # HostConfig coverage (capabilities, devices, sysctls, tmpfs,
    # extra hosts, DNS, init, shm, log config, ipc/pid/uts modes,
    # runtime, read-only rootfs, user) is preserved on recreate.
    # `_build_run_args` returns the FULL docker run argv including
    # `["docker", "run", "-d", "--name", own_name, ...]` and the
    # image at the end. We slice off the leading `docker run -d`
    # and the trailing image+cmd because the helper-container
    # update_script formats those separately.
    from update_checker import UpdateChecker as _UC
    # Fetch image's default Entrypoint/Cmd so _build_run_args can
    # avoid locking in the OLD image's tokens on update. Best-effort:
    # on failure we pass None which preserves pre-v1.19.0 behaviour.
    image_defaults = None
    # The same inspect says which version the new image is and how its
    # healthcheck is timed, for the helper's wait after the run (F8),
    # and its id, which a rollback note hands to the automatic check.
    new_version, new_health, new_id = "", None, ""
    try:
        ii = subprocess.run(
            ["docker", "image", "inspect", own_image],
            capture_output=True, text=True, timeout=10,
        )
        if ii.returncode == 0:
            data = json.loads(ii.stdout)
            if data:
                icfg = data[0].get("Config") or {}
                image_defaults = {
                    "Entrypoint": icfg.get("Entrypoint"),
                    "Cmd": icfg.get("Cmd"),
                }
                new_health = icfg.get("Healthcheck")
                new_id = str(data[0].get("Id") or "")
                new_version = str((icfg.get("Labels") or {}).get(
                    "org.opencontainers.image.version") or "")
    except (subprocess.SubprocessError, json.JSONDecodeError,
            IndexError, ValueError):
        pass
    # The OLD image's Config, so inherited Env/Labels/User/WorkingDir/
    # StopSignal/Healthcheck aren't pinned onto the new one (#35).
    # `config` is our own container inspect, so .Image is the image we
    # are currently running — the one we're updating away from.
    inherited = _UC._image_config(config.get("Image") or "")
    # Retire our own past mistake without anybody having to do anything.
    # 2.17.10 and beta.27 shipped `/sbin/tini` as ENTRYPOINT, and their
    # self-update pinned that path onto whatever image came next — so a
    # container created by those two carries it forever, keeps needing
    # the compatibility shim, and would never pick up a real init later.
    #
    # A swap is a recreate anyway, so the cheapest place to put that
    # right is here: when the container's entrypoint is that path and the
    # target image does not ask for it, forget the container's and let
    # the image's own apply. One normal update and the container is back
    # on the ordinary entrypoint, silently.
    #
    # Scoped to the self-update on purpose. `_build_run_args` also
    # rebuilds other people's containers, and one of those may use tini
    # because its author chose to — that is theirs to keep. This path
    # only ever rebuilds Docksentry's own container, where the path got
    # there because we put it there.
    config = _forget_legacy_entrypoint(config, image_defaults)
    full = _UC._build_run_args(config, own_image, own_name, image_defaults,
                               inherited=inherited,
                               cgroup_version=_UC._cgroup_version(),
                               cli=_local_cli())
    # full = ["docker", "run", "-d", "--name", own_name, ...flags..., own_image, ...cmd...]
    # We need just the flags between "-d" and own_image:
    try:
        img_idx = full.index(own_image)
        run_args = full[3:img_idx]   # the flags, between `-d` and the image
        cmd_args = full[img_idx + 1:]  # whatever belongs AFTER the image
    except ValueError:
        # Defensive — should never happen since we passed own_image
        run_args = full[3:-1]
        cmd_args = []

    # Everything after the image has to travel too. Dropping it was
    # survivable only while nothing ever landed there: an overridden
    # entrypoint puts its remaining tokens here, and a Cmd does as well.
    # Keeping the flag while discarding its arguments is worse than doing
    # neither — `--entrypoint python3` without the script it should run
    # gives a container that exits instantly and restarts forever.
    run_parts = " ".join(shlex.quote(a) for a in run_args)
    cmd_parts = " ".join(shlex.quote(a) for a in cmd_args)
    # The other networks of this container, read once with the primary
    # one (`_network_plan`): the helper hangs the new container into them
    # between its create and its start.
    short_id = (config.get("Id") or "")[:12]
    connects = [
        (net, _UC._network_connect_args(net, info, own_name, short_id,
                                        config=config, cli=_local_cli()))
        for net, info in _UC._network_plan(config)[2]]
    update_script = build_script(
        own_name, run_parts, own_image, cmd_parts=cmd_parts,
        stop_timeout=max(30, int(getattr(ctx.config,
                                         "docker_stop_timeout", 60) or 60)),
        note_path=getattr(ctx.config, "selfupdate_rollback_file", None),
        version=new_version,
        image_id=new_id,
        reply_to=reply_to,
        connects=connects,
        own_id=str(config.get("Id") or ""),
        policy=restart_policy(config),
        wait=health_wait(new_health,
                         (config.get("Config") or {}).get("Healthcheck")))

    # Launch a temporary helper container on the host that performs the swap.
    # This container survives because it runs independently on the Docker host.
    helper_name = f"{own_name}_updater"
    # One that runs is a helper still watching the version the last
    # self-update brought (F8), past the gates in `run` and the automatic
    # check — the daemon answered only by now. Removing it would leave
    # that update without a verdict; so this one does not happen.
    if helper_running(own_name) is True:
        raise HelperStillWatching(f"{helper_name} is still running")
    # Clean up any leftover helper from a previous attempt
    subprocess.run(["docker", "rm", "-f", helper_name],
                   capture_output=True, timeout=10)
    return config, helper_name, update_script


def swap(ctx, config, own_name, own_image, reply_to=None):
    """Execute selfupdate via a temporary helper container on the host.

    The old approach (Popen + sys.exit) failed because Docker kills all
    processes inside a container when PID 1 exits. Instead, we launch a
    short-lived helper container that runs on the host and performs the
    stop/rename/run/cleanup sequence from outside.
    """
    # Mark that the imminent restart is a self-update. The recreate sends
    # SIGTERM to our old container, which the signal handler records as a
    # generic external stop — without this marker the next boot would
    # mislabel the self-update as "external restart" (#2, @famewolf).
    write_marker(ctx, own_image, reply_to=reply_to,
                 own_id=str((config or {}).get("Id") or ""))
    # Everything from here to the helper's pull can raise — a run
    # argument that cannot be built, the removal of a leftover helper
    # timing out on a slow daemon — and the marker above and the
    # history row the caller wrote are already there. Taken back and
    # said, as for a helper that did not start (F4, A87/A91: measured
    # on a5b226e, the exception went up through `start`, nothing was
    # said after "restarting", and the next start filled the row in
    # as a successful "vX → vX").
    try:
        config, helper_name, update_script = _prepare_helper(
            ctx, config, own_name, own_image, reply_to=reply_to)
    except HelperStillWatching:
        _not_happened(ctx, ctx.t("selfupdate_helper_watching"), reply_to,
                      own=own_name)
        return
    except Exception as e:                                  # noqa: BLE001
        _not_happened(ctx, ctx.t("selfupdate_not_happened",
                                 error=str(e)[:200]), reply_to,
                      own=own_name)
        return

    # v1.22.2: pre-pull `docker:cli` so the helper launch is clean.
    # Previously the implicit auto-pull by `docker run` would write
    # progress to stderr ("Unable to find image 'docker:cli' locally"
    # + layer download lines), and if the auto-pull went sideways
    # (slow registry, transient network blip) the helper-launch
    # subprocess would surface that stderr as the failure message
    # — confusing users when the selfupdate then succeeded anyway.
    # Reported by @NotRetarded in #2.
    # A pull that times out or cannot run is a failed pull too: until the
    # review of 3999b85 its exception went up through `start`, which gave
    # the lock back with the marker and history row still claiming a
    # self-update.
    try:
        helper_pull = subprocess.run(
            ["docker", "pull", "docker:cli"],
            capture_output=True, text=True, timeout=120,
        )
    except Exception as e:                                  # noqa: BLE001
        helper_pull = types.SimpleNamespace(returncode=1, stdout="",
                                            stderr=str(e))
    # Being stopped by now (on a host reboot the daemon going down is also
    # what fails this pull): no helper is launched, whatever the pull
    # answered — it would stop, rename and recreate a container that
    # somebody else is stopping. Measured on 3999b85: a failed pull gave
    # the lock back and a queued update ran in the shutdown; a successful
    # one launched the helper anyway.
    if _being_stopped():
        _stopped_instead(ctx, own_name, reply_to)
        return
    if helper_pull.returncode != 0:
        _forget_records(ctx, own_name)
        ctx.send_message(ctx.t("selfupdate_helper_pull_failed", error=(
            helper_pull.stderr or helper_pull.stdout or "unknown"
        ).strip()[:200]))
        return

    # Mount the SAME host socket Docksentry itself uses (not a hardcoded
    # path) so the helper works on rootless Podman / custom sockets (#43).
    host_sock = host_docker_socket(config)
    helper_args = [
        "docker", "run", "-d",
        "--name", helper_name,
        "--rm",
        "-v", f"{host_sock}:/var/run/docker.sock",
    ]
    # Also mount our /data host dir so the helper can drop its output
    # where the next boot reads it — a --rm helper's stderr otherwise
    # vanishes, which is why we've never seen WHY the podman recreate
    # fails (#43). When mounted, redirect the whole swap script's output
    # into it; the next boot surfaces it if the recreate rolled back.
    host_data = host_mount_source(config, ctx.config.data_dir)
    run_script = update_script
    if host_data:
        helper_args += ["-v", f"{host_data}:{ctx.config.data_dir}"]
        run_script = logged_script(update_script, ctx.config.data_dir)
    helper_args += ["docker:cli", "sh", "-c", run_script]
    # The helper stops us within seconds of starting, and the update
    # queue lives in memory. Before it starts the swap flag goes up, so
    # nothing new is queued (every way in answers "updating itself"; the
    # queue checks it under its own lock). Only once it HAS started is
    # whatever was queued named to every channel and dropped — whoever
    # started this, and also when a release runs it from its `after` or
    # a scheduled pass holds the drainer back. Until Q16h the queue went
    # with the restart unnamed; in Q16h it was named and dropped before
    # the launch, so a helper that then failed had cost the queue for a
    # swap that never happened (Q16i, measured on 2ddd2a0). The pending
    # entries stay either way.
    #
    # A helper that does not start, whose launch times out, or that does
    # not stop us within the wait: the flag comes down, every channel
    # hears that the self-update did not happen (a timeout: that its
    # start could not be confirmed), and `start` gives the lock back and
    # starts the drainer, so the queue runs. Unless this process is being
    # stopped by then (`stopping`): then the lock stays with it whatever
    # the launch answered. A launch that hung may be the helper stopping
    # us, and the queue is named as for a swap; one that failed is not,
    # and every channel hears that the self-update is off because of the
    # stop (`_stopped_instead`).
    import time
    ctx._swap_in_flight = True
    try:
        result = subprocess.run(helper_args, capture_output=True, text=True,
                                timeout=30)
    except subprocess.TimeoutExpired as e:
        if _being_stopped():
            # The launch hung, and meanwhile something stops us — most
            # likely the helper it was starting. Marker and history row
            # stay: they may well be true.
            _stopped_anyway(ctx)
            return
        _not_confirmed(ctx, e.timeout, reply_to)
        return
    except Exception as e:                                  # noqa: BLE001
        _not_happened(ctx, ctx.t(
            "selfupdate_not_happened", error=str(e)[:200]), reply_to,
            own=own_name)
        return
    except BaseException:
        ctx._swap_in_flight = False
        raise

    if result.returncode != 0:
        _not_happened(ctx, ctx.t("selfupdate_not_happened", error=(
            result.stderr or result.stdout or "unknown").strip()[:200]),
            reply_to, own=own_name)
        return

    _drop_queue(ctx)
    # The helper container will stop us in ~3 seconds. The update lock
    # stays held from here on (see the `start` wrapper): nothing may
    # start a container update in the final seconds of this process.
    print(f"Selfupdate helper started ({helper_name}). Waiting for shutdown...")
    time.sleep(HELPER_WAIT)
    # Still here. Either the stop is under way — our SIGTERM handler has
    # set `stopping` and is shutting the services down, which can outlast
    # this wait — and then the lock stays with the process that is going
    # away. Or nothing stopped us: until Q16i the flag then stayed up and
    # the lock held for the life of the process, and every later update
    # was refused "updating itself" (measured on 2ddd2a0).
    if _being_stopped():
        return
    # The helper may be slow rather than broken (a pull of docker:cli
    # behind a slow link, a busy daemon): as long as the daemon says it
    # runs the lock stays with this swap and it is asked again, for at
    # most HELPER_HOLD_MAX seconds in all (on the clock: every question
    # may take its own 10 s timeout and still answer, and counting only
    # the sleeps let a slow daemon hold the lock for a good deal longer).
    # Not for the life of the process: updates must never hang on a stuck
    # helper.
    waited = HELPER_WAIT
    began = _monotonic() - HELPER_WAIT
    running = helper_running(own_name)
    while running is True and waited < HELPER_HOLD_MAX:
        if waited == HELPER_WAIT:
            print(f"Selfupdate helper ({helper_name}) still runs after "
                  f"{HELPER_WAIT} s — waiting for it, at most "
                  f"{HELPER_HOLD_MAX} s in all")
        time.sleep(HELPER_POLL)
        waited += HELPER_POLL
        if _being_stopped():
            return
        running = helper_running(own_name)
        # What really passed, a slow answer included.
        waited = max(waited, int(_monotonic() - began))
    if running is not False:
        # Still running at the cap, or the daemon gives no answer: what
        # it does is not known, so nothing is taken back (marker and
        # history row stay, as in `_not_confirmed`), nothing is removed
        # and the policy it lent stays too. The lock goes back.
        print(f"Selfupdate helper ({helper_name}) did not stop us within "
              f"{waited} s and is "
              f"{'still running' if running else 'not answering'} — "
              f"giving the update lock back, marker and history row stay")
        _not_settled(ctx, waited, reply_to)
        return
    print(f"Selfupdate helper ({helper_name}) did not stop us within "
          f"{waited} s — giving the update lock back")
    _policy_back_unstopped(ctx, config, own_name)
    _not_happened(ctx, ctx.t("selfupdate_not_stopped", seconds=waited),
                  reply_to, own=own_name, started=True)


def _monotonic():
    """`time.monotonic`, behind a name a check can drive."""
    import time as _time
    return _time.monotonic()


#: How long `swap` waits for the helper to stop this process.
HELPER_WAIT = 30

#: After that, as long as the daemon says the helper runs, it is asked
#: again every HELPER_POLL seconds, until HELPER_HOLD_MAX seconds since
#: the start in all.
HELPER_POLL = 5
HELPER_HOLD_MAX = 300


def _not_happened(ctx, text, reply_to=None, own=None, started=False):
    """The swap did not happen: the flag comes down (so `start` gives the
    lock back and kicks the drainer), and every channel hears `text` —
    the restart was announced to every channel, so is this. A private
    request leaves the Discord channel out, as the announcement did, and
    tells the asker instead. The self-update marker and the history row
    written for it are taken back (`own`, our container's name).

    Asked once more here whether a stop has begun: then the lock stays
    with the process that is going away, and nothing claims the current
    version keeps running. A helper that never started (`started` False)
    is not what stops us: its records go, and every channel hears that
    the self-update is off because of the stop (`_stopped_instead`). One
    that started may be what stops us: its records stay, and the queue is
    named as for a swap.
    Never raises, but for a context without `tell` (`_say_everywhere`)."""
    stop = _being_stopped()
    if stop and not started:
        print(f"Self-update helper did not start: {text}")
        _stopped_instead(ctx, own, reply_to)
        return
    if own is not None and not (stop and started):
        _forget_records(ctx, own)
    if stop:
        _stopped_anyway(ctx)
        return
    ctx._swap_in_flight = False
    _say_everywhere(ctx, text, reply_to)


def _not_confirmed(ctx, seconds, reply_to=None):
    """The helper's launch timed out: whether it started is not known. The
    flag comes down as for a swap that did not happen, and the words say
    what is known (follow-up of Q16i: until then "the helper container
    did not start", which nobody had measured there). The marker and
    the history row stay — should the helper start late after all, the
    next boot reads them right; the marker counts for an hour only."""
    ctx._swap_in_flight = False
    _say_everywhere(ctx, ctx.t("selfupdate_not_confirmed",
                               seconds=f"{seconds:g}"), reply_to)


def _not_settled(ctx, seconds, reply_to=None):
    """The helper did not stop this process and is still running after
    `seconds` (or the daemon does not say): its fate is not known. Marker
    and history row stay, as in `_not_confirmed` — a helper that finishes
    late is read right at the next start — and the flag comes down, so the
    lock goes back. A stop that began meanwhile is the helper's: flag and
    lock stay."""
    if _being_stopped():
        _stopped_anyway(ctx)
        return
    ctx._swap_in_flight = False
    # Whole seconds, as the sibling sentences have them: rounded minutes
    # came out as "0.8 minutes", with a decimal point in every language.
    _say_everywhere(ctx, ctx.t("selfupdate_helper_unsettled",
                               seconds=f"{round(seconds):d}"),
                    reply_to)


def _say_everywhere(ctx, text, reply_to=None):
    """What `_not_happened` and `_not_confirmed` say, where the restart
    notice went. Never raises because a channel failed.

    A context without `tell` does raise: that is a programming error, not
    a channel that is down. Until the third review of these edge cases it
    was swallowed here with the rest, and the automatic self-update, which
    handed the Telegram bot to `swap` and the bot had no `tell`, said
    none of its corrections anywhere (measured on 73505a7)."""
    tell = ctx.tell
    try:
        from notifier import DISCORD_CHANNELS
        tell(text, skip=DISCORD_CHANNELS if reply_to else ())
        if reply_to:
            ctx.send_message(text)
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not say that the self-update did not happen: {e}")


def _being_stopped():
    """True once main.py's SIGTERM/SIGINT handler has begun: it sets
    `stopping` as its first statement. Nothing is read from disk, so
    nothing unreadable can keep the lock (follow-up of Q16i)."""
    return stopping.is_set()


def _stopped_anyway(ctx):
    """A way out of `swap` that is not the swap, while this process is
    being stopped anyway: the flag stays up, so `start` keeps the lock
    and no queued update starts in the shutdown; the queue goes with the
    process, so it is named first, as for a swap. Never raises."""
    print("Self-update: this process is being stopped — keeping the "
          "update lock")
    _drop_queue(ctx)


def _stopped_instead(ctx, own_name, reply_to=None):
    """The self-update is off because this process is being stopped, and
    its helper certainly did not start: so it is not what stops us, and
    the stop may be a plain `docker stop` that brings nothing back. The
    records are taken back; the flag goes up (or stays), so `start` keeps
    the lock and no queued update starts in the shutdown. Every channel
    hears that the self-update did not happen because of the stop — the
    restart was announced to every channel — and the queue is named with
    the stop, not a restart (review of 3999b85: it said "restarts now").
    Never raises, but for a context without `tell` (`_say_everywhere`)."""
    print("Self-update: this process is being stopped before the helper "
          "started — keeping the update lock")
    if own_name is not None:
        _forget_records(ctx, own_name)
    ctx._swap_in_flight = True
    _say_everywhere(ctx, ctx.t("selfupdate_stopped_instead"), reply_to)
    _drop_queue(ctx, "update_queue_dropped_stopping")


def _same_id(a, b):
    """Two container ids that name one container (`same_container`)."""
    return same_container(a, b)


def _row_is_mine(entry, own_name, own_id):
    """A history row of the container I run as: the same name, or the id
    I write into the rows (`save_history`) — which also finds the row
    where I run as `<n>_old`."""
    if own_name and entry.get("container") == own_name:
        return True
    return bool(own_id) and _same_id(entry.get("container_id"), own_id)


def _mark_not_happened(entry):
    """The row of a self-update that did not happen, in the words
    `_forget_records` gives it."""
    entry["success"] = False
    entry["detail"] = re.sub(
        r"\(selfupdate (v\S+) → \?\)$",
        r"(selfupdate from \1 did not happen)", entry.get("detail") or "")


#: The helper's line where `docker rename` of the old container was
#: refused and it started the old one again, unchanged. Nothing was
#: swapped.
HELPER_BACKUP_FAILED_LINE = "Selfupdate backup failed — restarting unchanged"


def helper_log_failed(text):
    """Whether the helper's log says the swap failed outright: the new
    container could not be created or started and it rolled back, or the
    rename of the old one was refused. `rolling back` and the backup
    line are the helper's own words, nothing else writes them."""
    return "rolling back" in (text or "") or HELPER_BACKUP_FAILED_LINE in (
        text or "")


def helper_verdict_rolled_back(text):
    """Whether the helper's log, after its watch line, carries the
    verdict that the new container did not stay up (or that the daemon
    did not answer while it was checked): both end in the old container
    started again."""
    text = text or ""
    at = text.rfind(HELPER_WATCH_LINE)
    if at < 0:
        return False
    tail = text[at:]
    return HELPER_NOT_UP_LINE in tail or HELPER_NOANSWER_LINE in tail


#: A self-update row the new version has filled in: `(selfupdate vX → vY)`.
_FILLED_ROW = re.compile(r"\(selfupdate (v\S+) → (v\S+)\)$")


def settle_history_row(path, version, own_name="", own_id="",
                       helper_runs=None, log_text="", undone=False,
                       as_old=False):
    """What a start does with the history row the self-update wrote as
    `→ ?` (`save_history`), now that the new process knows its version.
    One of:

    - `"filled"`: the row got `v<version>`: the swap happened (or nothing
      says it did not) and this is the new version.
    - `"not_happened"`: the row carries MY container id, so I am the
      version that wrote it, and either the helper's log says the swap
      failed or the daemon says no helper runs: the swap did not happen.
      The row is marked failed, in `_forget_records`' words.
    - `"rolled_back"`: the helper's log has the verdict that the new
      container did not stay up: marked failed, " — rolled back" (no
      note needed; the note and this say the same). Also for a row the
      new version had filled in already (`vX → vY`, with me running X): it
      reaches its start within seconds, the verdict comes after 30 s to
      15 min.
    - `"open"`: the row carries my id but the helper still runs, or the
      daemon gave no answer about it (`helper_runs()` is not False): the
      swap may be about to happen, and the row stays as it is.
    - `"beside"`: the row carries my id, no helper runs, and I run under
      the name `<n>_old` (`as_old`) without the caller knowing the swap
      undone: the helper did rename me, so the swap went further than
      "did not happen", and how it ended is not mine to say from here.
      The row stays as it is. It was marked "did not happen", and the
      start said so, beside a `<n>` that kept restarting.
    - `""`: no such row.

    A row with my id, no helper, and a log in which the helper had made
    the new container (`_log_new_id`, an id that is not mine) with no
    verdict after it: the swap did happen, and I run again. Somebody
    took the old container back by hand (docs/updates.md). The row is
    `"rolled_back"`, not "did not happen".

    `undone`: the caller knows the swap did not complete (C7: I am the
    old container and the helper that swapped me is gone, or the new one
    was never started). My row, or one from before the rows had an id,
    is `"not_happened"` then without asking about the helper (a verdict
    in the log is still `"rolled_back"`); a row with another id is left.

    The row is the newest self-update row of my own container (by name or
    by my id), not only the last row of the file; an older `→ ?` row
    behind a newer self-update row is nobody's now. A row with another
    id, or one from before the rows had an id, is filled in as always: a
    re-tag or a rebuild of the same version is a new container with the
    same version, and a success. Without a name and an id of mine the
    last row of the file is looked at, as before. Never raises, but for
    a history that cannot be written (`OSError`)."""
    from container_store import (read_history, path_lock,
                                 atomic_write_json, HISTORY_KEEP)
    if not path or not os.path.exists(path):
        return ""
    with path_lock(path):
        history = read_history(path)
        if not history:
            return ""
        row = None
        if own_name or own_id:
            for entry in reversed(history):
                detail = entry.get("detail") or ""
                if (_row_is_mine(entry, own_name, own_id)
                        and isinstance(detail, str)
                        and "(selfupdate " in detail):
                    row = entry
                    break
        else:
            row = history[-1]
        if row is None:
            return ""
        detail = row.get("detail", "") or ""
        rid = row.get("container_id")
        mine = bool(own_id and rid and _same_id(rid, own_id))
        if not (isinstance(detail, str) and detail.endswith("→ ?)")):
            # The new version got to its start and filled the row in
            # (`vX → vY`, a success) long before the verdict came, and
            # the helper then took it back: I am X again. A verdict in
            # my log, a row that is mine and names me as the version it
            # came from, and not as the one it went to: rolled back. A
            # same-version row (a re-tag) or anyone else's is left alone.
            m = _FILLED_ROW.search(detail) if isinstance(detail, str) \
                else None
            if (m and row.get("success") is True
                    and m.group(1) == f"v{version}"
                    and m.group(2) != f"v{version}"
                    and (mine or not rid)
                    and helper_verdict_rolled_back(log_text)):
                row["success"] = False
                row["detail"] = detail + " — rolled back"
                atomic_write_json(path, history[-HISTORY_KEEP:], indent=2)
                return "rolled_back"
            return ""
        outcome = "filled"
        if rid and not own_id:
            # The row names a container and I do not know which one I
            # am (the daemon did not answer): nothing is known, nothing
            # is written.
            return "open"
        if helper_verdict_rolled_back(log_text) and (mine or not rid):
            # The new container ran and the helper took it back: a
            # rollback, whatever the note says or whether there is one.
            outcome = "rolled_back"
        elif helper_log_failed(log_text) and (mine or not rid):
            # The helper's own words that the swap failed: they say it
            # for a row from before the rows had an id too.
            outcome = "not_happened"
        elif undone:
            if rid and not mine:
                return ""
            outcome = "not_happened"
        elif mine:
            try:
                runs = helper_runs() if helper_runs else None
            except Exception:                               # noqa: BLE001
                runs = None
            if runs is not False:
                return "open"
            if row.get("helper_log") is False and not (log_text or "").strip():
                # The helper had no data directory to write to: no log
                # says what it did, and it is gone. Not known that the
                # swap did not happen; the row stays as it is.
                return "open"
            if as_old:
                return "beside"
            made = _log_new_id(log_text)
            outcome = ("rolled_back" if made and not _same_id(made, own_id)
                       else "not_happened")
        if outcome == "not_happened":
            _mark_not_happened(row)
        elif outcome == "rolled_back":
            row["success"] = False
            row["detail"] = detail + " — rolled back"
        else:
            row["detail"] = detail[:-len("?)")] + f"v{version})"
        atomic_write_json(path, history[-HISTORY_KEEP:], indent=2)
        return outcome


def open_row_of(path, own_id):
    """Whether the newest self-update row that carries my container id
    (`save_history`) is still open (`→ ?`): I wrote it before a swap
    that has not settled. False for anything else. Never raises."""
    if not path or not own_id or not os.path.exists(path):
        return False
    try:
        from container_store import read_history
        history = read_history(path) or []
    except Exception:                                       # noqa: BLE001
        return False
    for entry in reversed(history):
        detail = entry.get("detail") or ""
        if (isinstance(detail, str) and "(selfupdate " in detail
                and _same_id(entry.get("container_id"), own_id)):
            return detail.endswith("→ ?)")
    return False


def fill_in_version(path, version, own_name="", own_id="", helper_runs=None,
                    log_text=""):
    """Fill in the `→ ?` the history row of a self-update was written
    with, now that the new process knows its version
    (`settle_history_row`). True when it wrote a version."""
    return settle_history_row(path, version, own_name, own_id,
                              helper_runs, log_text) == "filled"


def read_rollback_note(config):
    """The note the helper leaves when the new version did not stay up
    and it rolled back (F8), read once and removed — or None. Read like
    the exit marker (`recovery.consume_marker`): one that cannot be read
    is set aside, not read again on every start."""
    from recovery import consume_marker
    return consume_marker(getattr(config, "selfupdate_rollback_file", None),
                          "self-update rollback note")


def note_names_me(note, own_image_id, own_image_ref, version):
    """Whether the rollback note names the version that reads it. The
    helper writes the note about the new version before it removes it,
    and a start that came in between, or one where nothing was removed
    (the daemon did not answer), read it about itself and said it had
    gone back. The same image id (`canon_image_id`) and the same image
    reference: the id alone is the same for a re-tag of the very bits
    (`/selfupdate latest` onto a container on a version tag), and the
    note names the moving tag then. Without an id on either side, the
    same version."""
    if not isinstance(note, dict):
        return False
    theirs = canon_image_id(note.get("image_id"))
    mine = canon_image_id(own_image_id)
    if _IMAGE_ID.fullmatch(theirs) and _IMAGE_ID.fullmatch(mine):
        ref = str(note.get("image") or "")
        return theirs == mine and (not ref or ref == str(own_image_ref or ""))
    named = str(note.get("version") or "").strip()
    named = named[1:] if named.startswith("v") else named
    return bool(named) and named == str(version or "")


def read_rollback_note_for(config, is_mine, helper_runs):
    """`(note, mine)`: the rollback note like `read_rollback_note`, but
    one that names the version that reads it (`is_mine(note)`) is not a
    rollback: `(note, True)`. That note stays where it is while the
    helper may still be at work (`helper_runs()` is not False): it is
    meant for the version the helper brings back. Otherwise it is
    removed, so a later step back does not find it. A note that is not
    mine is read and removed as always: `(note, False)`."""
    path = getattr(config, "selfupdate_rollback_file", None)
    note = None
    if path and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                note = json.load(f)
        except Exception:                                   # noqa: BLE001
            note = None
        if isinstance(note, dict):
            try:
                mine = bool(is_mine(note))
            except Exception:                               # noqa: BLE001
                mine = False
            if mine:
                try:
                    runs = helper_runs()
                except Exception:                           # noqa: BLE001
                    runs = None
                if runs is False:
                    try:
                        os.unlink(path)
                    except OSError as e:
                        print(f"Could not remove the self-update rollback "
                              f"note (non-fatal): {e}")
                return note, True
    return read_rollback_note(config), False


def note_reply_to(note):
    """Who asked in private for the self-update the note `note` rolled
    back (#63), or None. The marker that says so is usually gone by
    the time the start rolled back to reads it: the new version got as
    far as its own start and consumed it (F8 review)."""
    reply = note.get("reply_to") if isinstance(note, dict) else None
    return reply if isinstance(reply, dict) and reply else None


#: What an image id in the note looks like.
_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{12,64}")


def canon_image_id(text):
    """`text` as Docker writes an image id: `sha256:<hex>`. The Podman
    CLI gives the same 64 hex digits without the prefix (measured,
    Podman 4.9.3: `podman inspect` of a container and `podman image
    inspect`; its compat API and the Docker CLI against its socket add
    the prefix). Compared as they come, the rolled-back start wrote no
    refused image under Podman and the automatic self-update took the
    failing one again (review of 1391caf). Anything else stays as it
    is."""
    text = str(text or "").strip()
    if re.fullmatch(r"[0-9a-f]{64}", text):
        return "sha256:" + text
    return text


#: The helper's reasons that are a verdict on the new version
#: (`_alive_check`). `noanswer` is none: the daemon did not say.
VERDICTS = ("exited", "restarted", "unhealthy", "gone")

#: The reason for a second restart from outside in the watch (`docker
#: restart`: a new StartedAt, the count unchanged). It rolls back, as
#: decided for the beta.3 plan, but it is no verdict on the image: the
#: version never died (Docker 29.10.2, Podman 4.9.4 and 5.8.9, measured
#: 21.12.2026: RestartCount 0 after each restart), so nothing leaves it
#: out afterwards and the sentence says what happened
#: (`selfupdate_restarted_outside`). Until then it was `restarted`, and a
#: good image was refused.
RESTARTED_OUTSIDE = "restarted_outside"

#: `stays_up`'s word for a container that was created and never started
#: (`docker create` done, the helper died before `docker start`), still so
#: at the end of the come-up wait. Not a verdict: the image was never
#: tried, so nothing refuses it (`remember_refused`), and the swap did not
#: happen. Docker does not start such a container at a daemon start, not
#: even with `always`; Podman's boot unit does when its policy is `always`
#: (both measured for the beta.3 plan).
NOT_STARTED = "not_started"

#: The first word of the reason where the daemon itself could not start
#: the new container after a cut-off watch (`single_instance.
#: _start_error`), followed by `: <the daemon's words>`. Not a verdict:
#: the helper's own start of it had gone through, so the image starts;
#: what kept it down is the host (a published port the old container
#: holds, measured on Docker 29.10.2). Nothing refuses the image.
START_REFUSED = "start_refused"


def remember_refused(config, note):
    """Keep the id of the image the note says did not stay up, for
    `refused_image`. True when it wrote. Never raises.

    Only for a verdict (`VERDICTS`). After `noanswer` the automatic
    self-update left out an image that may be fine, and the message
    said so, until a newer one was pushed (pre-tag audit of 3.0,
    P25)."""
    path = getattr(config, "selfupdate_refused_file", None)
    image_id = str((note or {}).get("image_id") or "") if isinstance(
        note, dict) else ""
    image_id = canon_image_id(image_id)
    if not path or not _IMAGE_ID.fullmatch(image_id):
        return False
    if note.get("reason") not in VERDICTS:
        return False
    try:
        import time as _time
        from container_store import atomic_write_json
        atomic_write_json(path, {"image_id": image_id,
                                 "version": str(note.get("version") or ""),
                                 "ts": _time.time()})
        return True
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not remember the rolled-back image (non-fatal): {e}")
        return False


def refused_image(config):
    """The id of the last image a self-update rolled back from, or "".

    The automatic self-update leaves that image alone: after the
    rollback the tag still points at it, and every scheduled tick
    swapped again — minutes on the failing version and another rollback
    message each time (F8 review). A new image under the tag has
    another id and is taken; /selfupdate and the Web UI button (both
    `start`, Telegram on or off) are somebody asking and are not held
    back. A file that cannot be read holds
    nothing back."""
    path = getattr(config, "selfupdate_refused_file", None)
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as f:
            image_id = str((json.load(f) or {}).get("image_id") or "")
    except (OSError, ValueError, AttributeError):
        return ""
    return image_id if _IMAGE_ID.fullmatch(image_id) else ""


def forget_refused(config, running_id):
    """Forget the refused image once it is the one running: a later
    /selfupdate took it and it stayed up. Asked by the automatic check
    after its watch gate, so never during a watch; should that image be
    rolled back again, the rolled-back start keeps its id again. True
    when it removed the file. Never raises."""
    path = getattr(config, "selfupdate_refused_file", None)
    if not path or not running_id or (
            refused_image(config) != canon_image_id(running_id)):
        return False
    try:
        os.unlink(path)
        print(f"Selfupdate check: {running_id[:19]} runs, no helper "
              f"watching it — no longer left out")
        return True
    except OSError as e:
        print(f"Could not forget the rolled-back image (non-fatal): {e}")
        return False


def _not_alive_name(note):
    """What did not come up, for the words and the history: `v<label>`,
    else the image reference, else "?"."""
    note = note if isinstance(note, dict) else {}
    version = str(note.get("version") or "")
    if version:
        return version if version.startswith("v") else f"v{version}"
    return str(note.get("image") or "") or "?"


def rollback_message(t, note, running, log_text="", skipped=False):
    """What the rolled-back start says on the channels (F8): which
    version did not stay up, that `running` is back, and the end of the
    helper's log when there is one (the reason and the new container's
    last lines). `skipped`: the image id was kept (`remember_refused`),
    so the automatic self-update leaves this image out — said, with
    /selfupdate and the Web UI button as the ways to try it again (F8
    review: a rollback after a passing outage kept AUTO_SELFUPDATE off
    that release, and only a log line said so. The button is named
    since headless installs have nothing else)."""
    # `noanswer`: the daemon never said how the new version did, so not
    # "did not stay up after it started" (pre-tag audit of 3.0, P25).
    _why = note.get("reason") if isinstance(note, dict) else None
    key = ("selfupdate_not_alive_noanswer" if _why == "noanswer"
           # Two restarts from outside: the version did not die, and the
           # sentence says so (live repeat, 21.12.2026).
           else "selfupdate_restarted_outside" if _why == RESTARTED_OUTSIDE
           else "selfupdate_not_alive")
    text = t(key, new=_not_alive_name(note), old=f"v{running}")
    if skipped:
        text += " " + t("selfupdate_not_alive_skip")
    tail = (log_text or "").strip()[-900:]
    # The reason is in the note too. Without a log, or with last lines
    # long enough to push the helper's reason line out of the 900
    # characters, it is put back in front — only a plain word, it goes
    # into a code block on every channel.
    reason = str(note.get("reason") or "") if isinstance(note, dict) else ""
    if not re.fullmatch(r"[a-z_]+", reason):
        reason = ""
    line = HELPER_NOANSWER_LINE if reason == "noanswer" else HELPER_NOT_UP_LINE
    if reason and f"{line} ({reason})" not in tail:
        tail = f"{line} ({reason})" + (
            f"\n…\n{tail}" if tail else "")
    if tail:
        text += "\n" + t("selfupdate_not_alive_log", detail=tail)
    return text


def rollback_log_line(note):
    """The log line of the start that was rolled back to, in front of the
    helper's output: what happened by the note's reason, as
    `rollback_message` says it on the channels. It said "did not stay
    up" for a version that was restarted from outside and never died,
    and for a daemon that never said how the version did."""
    why = note.get("reason") if isinstance(note, dict) else None
    if why == RESTARTED_OUTSIDE:
        what = ("the new version was restarted from outside twice while "
                "it was being checked, it did not crash")
    elif why == "noanswer":
        what = ("the daemon gave no answer while the new version was "
                "checked, so whether it stayed up is not known")
    else:
        what = "the new version did not stay up"
    return f"Self-update rolled back, {what} — helper output:"


def mark_rolled_back(path, note, container=None, old=None, own_id=""):
    """The history row of a self-update that was rolled back (F8): the
    last self-update row still claiming success — `→ ?`, or `→ v…` if
    the new version got as far as filling it in — is marked failed and
    ends in " — rolled back", which the weekly report counts. Until F8
    the next start filled in its own version, and the history showed a
    successful `vX → vX`. True when it wrote. Never raises.

    With `container` and `old` (the take-back of `<n>_old`), only the
    row of that very self-update: the newest self-update row of
    `container`, from v`old` to `?` or to the version the note names.
    Anything else is left alone — the take-back marked a weeks-old
    success as rolled back (delta audit over F12). The newest
    self-update row of `container` is the only one, also when it is one
    that did not happen: an older success behind it is left alone.
    `own_id`: a row with my id is mine too, whatever name I run under.
    A note that names no readable version (a `:dev` image, none at all)
    matches any `→ v…` of that row."""
    from container_store import (read_history, path_lock,
                                 atomic_write_json, HISTORY_KEEP)
    if not path or not os.path.exists(path):
        return False
    pat = re.compile(r"\(selfupdate (v\S+) → (?:\?|v\S+)\)$")
    strict = container is not None
    to = re.compile(r"→ (\?|v\S+)\)$")
    named = str((note or {}).get("version") or "") if isinstance(
        note, dict) else ""
    readable = changelog.version_key(named.lstrip("v")) != changelog.version_key("")
    try:
        with path_lock(path):
            history = read_history(path)
            for entry in reversed(history):
                detail = entry.get("detail") or ""
                if strict:
                    # The newest self-update row of `container` is the
                    # only one this can be.
                    if (not _row_is_mine(entry, container, own_id)
                            or not isinstance(detail, str)
                            or "(selfupdate " not in detail):
                        continue
                    m = pat.search(detail)
                    if (not m or entry.get("success") is not True
                            or m.group(1) != f"v{old}"
                            or (readable and to.search(detail).group(1) not in (
                                "?", _not_alive_name(note)))):
                        return False
                if (entry.get("success") is True and isinstance(detail, str)
                        and pat.search(detail)):
                    entry.update(success=False, detail=pat.sub(
                        lambda m: (f"(selfupdate {m.group(1)} → "
                                   f"{_not_alive_name(note)}) — rolled back"),
                        detail))
                    atomic_write_json(path, history[-HISTORY_KEEP:],
                                      indent=2)
                    return True
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not mark the rolled-back self-update in the "
              f"history (non-fatal): {e}")
    return False


def _forget_records(ctx, own_name):
    """Take back what was written for a self-update that did not happen:
    the marker (read on the next start as "a self-update happened" for an
    hour) and the history row `save_history` wrote before the swap
    (`success: True`, `→ ?`, which the next boot fills in with whatever
    version is running). The row is kept, marked failed, so the history
    shows the attempt without claiming it. Never raises."""
    path = getattr(ctx.config, "selfupdate_marker_file", None)
    if path:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError as e:
            print(f"Could not remove the selfupdate marker (non-fatal): {e}")
    path = getattr(ctx.config, "history_file", None)
    if not path or not os.path.exists(path):
        return
    try:
        # The one reader of the history (a stray byte or a wrong shape
        # reads as empty, not as an exception), under the writers' lock.
        from container_store import (read_history, path_lock,
                                     atomic_write_json, HISTORY_KEEP)
        with path_lock(path):
            history = read_history(path)
            for entry in reversed(history):
                detail = entry.get("detail") or ""
                if (entry.get("container") == own_name
                        and entry.get("success") is True
                        and detail.endswith("→ ?)")):
                    _mark_not_happened(entry)
                    atomic_write_json(path, history[-HISTORY_KEEP:],
                                      indent=2)
                    return
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not correct the selfupdate history (non-fatal): {e}")


def logged_script(update_script, data_dir):
    """`update_script` with all its output going to the helper log in
    `data_dir`, for `sh -c` in the helper container.

    The path is quoted, so a DATA_DIR with spaces or shell characters in
    it stays one file name.
    """
    logpath = f"{data_dir}/selfupdate_helper.log"
    return f"({update_script}) > {shlex.quote(logpath)} 2>&1"


#: What the helper writes before `docker run -d` (the h0 line,
#: `HELPER_H0_LINE`, comes between), and once the new container stayed
#: up. A start reads them to tell whether the
#: helper is still watching it (`take_helper_log`).
HELPER_WATCH_LINE = ("Selfupdate: starting the new container — the old "
                     "one stays until the new one is up")
HELPER_KEPT_LINE = ("Selfupdate: the new container stayed up — removing "
                    "the old one")
#: The helper's one line for a restart from outside in the watch (a new
#: StartedAt, the RestartCount unchanged): the window starts again.
HELPER_OUTSIDE_LINE = ("Selfupdate: the new container was restarted from "
                       "outside, not by a crash — the watch starts again")
#: The start of the line the helper writes when it rolls back (F8),
#: followed by ` (<reason>)`.
HELPER_NOT_UP_LINE = "Selfupdate: the new container did not stay up"
#: …and its line where the daemon gave no answer (`noanswer`): whether
#: the new container stayed up is not known, so the line does not say it
#: did not (delta audit of 3.0: it contradicted the headline above it).
HELPER_NOANSWER_LINE = ("Selfupdate: the daemon did not answer while the "
                        "new container was checked")
#: The helper's line for a network it could not hang the new container
#: into, followed by ` <network>: <what the daemon said>`. No rollback:
#: the new version says it (`network_lines`).
HELPER_NETWORK_LINE = ("Selfupdate: the new container could not be "
                       "connected to the network")


#: …and the line after it with the arguments the helper used for that
#: `network connect` (aliases, addresses, links), followed by
#: ` <network>: <arguments>`: the command the new version names has them.
HELPER_NETWORK_CMD_LINE = ("Selfupdate: the arguments of the network "
                           "connect that failed for")


def network_commands(text):
    """`{network: arguments}` from `HELPER_NETWORK_CMD_LINE`: what the
    helper passed to `docker network connect`, ready to paste after the
    CLI name."""
    out = {}
    for ln in (text or "").splitlines():
        if ln.startswith(HELPER_NETWORK_CMD_LINE + " "):
            net, sep, args = ln[len(HELPER_NETWORK_CMD_LINE) + 1:].partition(
                ": ")
            if sep and net and args.strip():
                out[net] = args.strip()
    return out


def network_lines(text):
    """`[(network, the daemon's words), ...]` from the helper's log: the
    networks it could not hang the new container into."""
    out = []
    for ln in (text or "").splitlines():
        if ln.startswith(HELPER_NETWORK_LINE + " "):
            net, sep, words = ln[len(HELPER_NETWORK_LINE) + 1:].partition(
                ": ")
            if sep and net:
                out.append((net, words.strip()))
    return out


#: Where a start keeps which self-update it said the missing networks of
#: (the new container's id), so one self-update is said once.
NETWORKS_SAID_NAME = "selfupdate_networks_said.json"


def _log_new_id(text):
    """The id of the new container the helper's log names: the last line
    of 64 hex after its watch line (`docker create` prints it before the
    start), or ""."""
    at = (text or "").rfind(HELPER_WATCH_LINE)
    if at < 0:
        return ""
    ids = [ln.strip() for ln in text[at + len(HELPER_WATCH_LINE):].splitlines()
           if re.fullmatch(r"[0-9a-f]{64}", ln.strip())]
    return ids[-1] if ids else ""


def networks_to_say(config, text, own_id):
    """The networks the helper could not hang the new container into
    (`network_lines`), where this very container is that new one and the
    self-update was not said yet: `[(network, words), ...]`, else `[]`.
    Said once per self-update: the new container's id is kept in the data
    directory. The log is only read, never taken. Never raises."""
    try:
        lines = network_lines(text)
        new_id = _log_new_id(text)
        if not lines or not new_id or not same_container(new_id, own_id):
            return []
        path = os.path.join(getattr(config, "data_dir", "") or ".",
                            NETWORKS_SAID_NAME)
        try:
            with open(path, encoding="utf-8") as f:
                if (json.load(f) or {}).get("id") == new_id:
                    return []
        except (OSError, ValueError, AttributeError):
            pass
        from container_store import atomic_write_json
        atomic_write_json(path, {"id": new_id})
        return lines
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not read the helper's network lines (non-fatal): {e}")
        return []


#: …and right after its watch line, followed by ` <h0>`: the old
#: container's health before the stop, the one word `HEALTH_FORMAT` gives
#: (`unknown` where the daemon gave none). Only with `healthy` does the
#: helper wait for the new one's verdict (`_alive_check`), and `<n>`
#: watching itself after a cut-off watch follows it from here
#: (`cut_off_health`). The words come first on the line, so it never
#: reads as the container id `docker run -d` writes after it.
HELPER_H0_LINE = "Selfupdate: health of the old container before the stop:"

#: The helper's first line, before it stops anything, followed by
#: ` <container id> <restart policy>`: the old container and the policy
#: its owner gave it (`none` for none). The start that comes up after a
#: helper died half-way reads it (`prep_line`): which container was the
#: old one, and which policy goes back on it.
HELPER_PREP_LINE = ("Selfupdate: before the stop, the old container and its "
                    "restart policy:")
#: …and the line for a `docker update --restart` the daemon refused,
#: followed by ` <container id> to <policy>: <what the daemon said>`
#: (Podman 4.9 has no `update --restart`). Nothing else follows from it.
HELPER_POLICY_LINE = ("Selfupdate: the daemon would not change the restart "
                      "policy of")


def prep_line(text):
    """`(container id, policy)` of the helper's last `HELPER_PREP_LINE` in
    `text`, or `("", "")`."""
    at = (text or "").rfind(HELPER_PREP_LINE + " ")
    if at < 0:
        return "", ""
    words = text[at + len(HELPER_PREP_LINE) + 1:].split("\n", 1)[0].split()
    if (len(words) != 2 or not re.fullmatch(r"[0-9a-f]{12,64}", words[0])
            or not re.fullmatch(r"[a-z-]+", words[1])):
        return "", ""
    return words[0], words[1]


def after_prep(text):
    """The lines the helper wrote after its last `HELPER_PREP_LINE`, its
    own policy lines left out: none means it had not got past the stop
    yet (or was killed in it)."""
    at = (text or "").rfind(HELPER_PREP_LINE + " ")
    if at < 0:
        return []
    rest = text[at:].split("\n")[1:]
    return [ln for ln in rest
            if ln.strip() and not ln.startswith(HELPER_POLICY_LINE)]


def swap_said(text):
    """Whether the helper's log after its prep line carries its own words
    for how the swap ended: kept, a verdict, a failed create/start, a
    refused rename. Without any of them a helper that is gone died
    half-way."""
    at = (text or "").rfind(HELPER_PREP_LINE + " ")
    tail = text[at:] if at >= 0 else (text or "")
    return (HELPER_KEPT_LINE in tail or helper_log_failed(tail)
            or helper_verdict_rolled_back(tail))


def policy_back(run, target, current, policy, who=""):
    """Put the owner's `policy` from the helper's prep line back on
    `target` (an id): only where it is `unless-stopped` and the container
    has the `always` the helper lent it (`current`, its policy now). True
    when the daemon did it, False when it refused or did not answer,
    None when there was nothing to do. Never raises."""
    if policy != "unless-stopped" or current != "always" or not target:
        return None
    try:
        r = run(["update", f"--restart={policy}", target], timeout=20)
    except Exception as e:                                  # noqa: BLE001
        print(f"Self-update: no answer to the restart policy of "
              f"{who or target} ({e})")
        return False
    if getattr(r, "returncode", 1) != 0:
        print(f"Self-update: the daemon would not give {who or target} its "
              f"restart policy {policy} back: "
              f"{(getattr(r, 'stderr', '') or '').strip()[:200]}")
        return False
    print(f"Self-update: {who or target} has its restart policy {policy} "
          f"back (the helper had lent it `always` for the swap).")
    return True


def restart_policy(ins):
    """The restart policy's name in an inspect dict, "" for none."""
    return str((((ins or {}).get("HostConfig") or {}).get("RestartPolicy")
                or {}).get("Name") or "")


def _policy_back_unstopped(ctx, config, own_name):
    """The helper ended without stopping me (it is gone and I still run):
    its prep line names me, so the `always` it lent me goes back to
    `unless-stopped`, and its log goes, or a later start would read a
    swap cut off half-way. Left alone while the helper still runs, or
    the daemon does not say: it may still be on its way. Never raises."""
    try:
        if helper_running(own_name) is not False:
            return
        path = getattr(ctx.config, "selfupdate_helper_log", None) or (
            os.path.join(getattr(ctx.config, "data_dir", "") or ".",
                         "selfupdate_helper.log"))
        text = peek_helper_log(path)
        pid, pol = prep_line(text)
        if pid and same_container(pid, (config or {}).get("Id")):
            # My policy now is the one the helper lent me where it got that
            # far; the inspect `config` is from before the helper ran.
            policy_back(_local_run(), pid, "always", pol, own_name)
        if text:
            take_helper_log(path, wait_for_helper=False)
    except Exception as e:                                  # noqa: BLE001
        print(f"Self-update: could not put my restart policy back after "
              f"the helper (non-fatal): {e}")


def helper_still_watching(text, mtime, now=None, running=None):
    """True while the helper is still on the new container: it started
    it and has neither kept it nor rolled back a failed run. A verdict
    of "did not stay up" counts as still going — the rollback follows,
    and the start it brings back reads the log.

    `running` is what the daemon said about `<own>_updater`
    (`helper_running`), and it comes first. False — stopped, or not
    there — is no watch, whatever the log `text` says: a helper that
    went away mid-watch (a daemon restart, a reboot, removed by hand)
    leaves the watch line without a verdict, and the log alone held
    /restart back for up to HEALTH_WAIT_MAX + 120 s with nothing
    watching (F8 review, measured). True is a watch unless the log
    already has the verdict; that holds without any log, for a helper
    that has no data directory to write it to. Only None — no answer —
    leaves it to the log: the watch line and no verdict, last written
    (`mtime`) less than HEALTH_WAIT_MAX + 120 s ago."""
    import time as _time
    if running is False:
        return False
    if HELPER_KEPT_LINE in text or "rolling back" in text:
        return False
    if running is True:
        return True
    if HELPER_WATCH_LINE not in text:
        return False
    return (now if now is not None else _time.time()) - mtime < (
        HEALTH_WAIT_MAX + 120)


def helper_running(own_name, run=None):
    """Whether the daemon says the helper `<own_name>_updater` runs:
    True, False (stopped, or no such container) or None (no name, no
    answer, or some other refusal). `run(args, timeout=…)` is the
    backend's runner without the CLI name.

    Without one it is the local backend (`container_backend.
    default_backend`): the one `inspect_self` found our own name
    through, and the one /restart and the automatic check pass in. So
    every gate asks the same CLI. Until the should-fix batch to 3610468
    /selfupdate and `_prepare_helper` asked a plain `docker` of their
    own, and with CONTAINER_CLI=podman two gates asked two CLIs. The
    helper itself is still started and removed with plain `docker`
    (PodmanBackend's known limitation)."""
    if not own_name:
        return None
    if run is None:
        import container_backend
        run = container_backend.default_backend().run
    try:
        r = run(["inspect", "--format", "{{.State.Running}}", "--type",
                 "container", f"{own_name}_updater"], timeout=10)
    except Exception as e:                                  # noqa: BLE001
        print(f"Selfupdate: no answer whether the helper runs ({e})")
        return None
    said = (getattr(r, "stdout", "") or "").strip().lower()
    if getattr(r, "returncode", 1) == 0:
        if said == "true":
            return True
        if said == "false":
            return False
        return None
    from hostcheck import _gone
    return False if _gone(f"{getattr(r, 'stderr', '') or ''} {said}") else None


def settling_now():
    """True while this version still watches itself after a start beside
    a cut-off self-update (`single_instance.settling`). The next
    helper's script begins with `rm -f <n>_old`, and that is the only
    way back until this version has stayed up."""
    try:
        import single_instance
        return single_instance.settling()
    except Exception:                                       # noqa: BLE001
        return False


def helper_watching(config, own_name, run=None):
    """True while a self-update helper still watches the new version
    (`helper_still_watching`): the daemon asked first, the helper log in
    `config` read for the verdict, or for everything where the daemon
    does not answer. A log that cannot be read is no log."""
    running = helper_running(own_name, run)
    text, mtime = "", 0.0
    path = getattr(config, "selfupdate_helper_log", None)
    if path:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
            mtime = os.path.getmtime(path)
        except OSError:
            text, mtime = "", 0.0
    return helper_still_watching(text, mtime, running=running)


#: Where a start inside the watch keeps who asked for the self-update
#: (`keep_watch_reply`), in the data directory.
WATCH_REPLY_NAME = "selfupdate_watch_reply.json"

#: Words after the watch line that are the watch's end: kept, rolled
#: back, or a recreate that failed outright.
_WATCH_ENDS = (HELPER_KEPT_LINE, HELPER_NOT_UP_LINE, HELPER_NOANSWER_LINE,
               "rolling back")


def cut_off_watch(config):
    """The id of the new container a self-update helper was watching when
    it went away without a verdict, from its log; "" for anything else.

    The helper writes its watch line and the old one's health
    (`HELPER_H0_LINE`, never a line of 64 hex), then `docker run -d`
    writes the new container's id under them (the full 64 hex on a line of its own,
    measured with Docker 29.5.3 and Podman 4.9.3; a warning and pull
    lines may come before it), and then only `HELPER_OUTSIDE_LINE` (a
    restart from outside, in the middle of the watch; it holds no 64 hex
    and none of `_WATCH_ENDS`) until the verdict (`build_script`). A log that ends there is a
    watch a reboot or a Docker restart cut off. Only that, with the id
    of the very container that is `<n>` now, lets `<n>_old` take the
    version back (delta audit over F12): a `<n>_old` Podman keeps at
    its restart policy came up at later boots and took back a good `<n>`
    that restarted once inside its half minute."""
    path = getattr(config, "selfupdate_helper_log", None)
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return ""
    at = text.rfind(HELPER_WATCH_LINE)
    if at < 0:
        return ""
    rest = text[at + len(HELPER_WATCH_LINE):]
    if any(word in rest for word in _WATCH_ENDS):
        return ""
    # `docker run -d` writes its stderr into the same log, and lines can
    # come before the id: Docker's "WARNING: Published ports are
    # discarded …" with host networking and ports, and the pull lines of
    # an image not there yet ("Unable to find image … locally", "<12
    # hex>: Pulling fs layer"). The helper runs the docker CLI against
    # Podman's socket too, and there it writes no such warning, only the
    # Docker-style pull lines; the Podman CLI's own "Port mappings have
    # been discarded …" never reaches this log (measured 03.12.2026,
    # Docker 29.5.3 and Podman 4.9.3). So the id is the last line that is
    # one; nothing else writes 64 hex on a line of its own before the
    # verdict (`HELPER_OUTSIDE_LINE` comes in the middle and has none).
    ids = [ln.strip() for ln in rest.splitlines()
           if re.fullmatch(r"[0-9a-f]{64}", ln.strip())]
    return ids[-1] if ids else ""


def cut_off_health(config):
    """The old container's health before the stop, as the helper of the
    last watch in the log wrote it after its watch line
    (`HELPER_H0_LINE`): `healthy`, `unhealthy`, `starting`, `none` or
    `unknown`. None where there is no such line: a helper from before
    F16, or no log. Read for the watch `cut_off_watch` reads."""
    path = getattr(config, "selfupdate_helper_log", None)
    if not path:
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return None
    at = text.rfind(HELPER_WATCH_LINE)
    if at < 0:
        return None
    for ln in text[at + len(HELPER_WATCH_LINE):].splitlines():
        if ln.startswith(HELPER_H0_LINE):
            return ln[len(HELPER_H0_LINE):].strip() or "unknown"
    return None


def same_container(a, b):
    """Whether two container ids name the same container: equal, or one
    the other's start (12 hex at least)."""
    a, b = str(a or "").strip(), str(b or "").strip()
    if len(a) < 12 or len(b) < 12:
        return False
    return a.startswith(b) or b.startswith(a)


def _watch_reply_path(config):
    return os.path.join(getattr(config, "data_dir", "") or ".",
                        WATCH_REPLY_NAME)


def keep_watch_reply(config, reply_to, fresh=True, own_id="",
                     helper_base=""):
    """Keep who asked for the self-update, for the start that may take
    the version back (`watch_reply`). Called by every start once it has
    read the self-update marker, which it removes; `fresh` says whether
    this start read one that counts (`reply_to` is who asked in it): less
    than an hour old, or older and tied to the cut-off watch
    (`marker_reply`, review of 0598f4f).

    A fresh marker inside a helper's watch (`cut_off_watch` names the
    container watched) with a private ask: who asked is written down
    under that id; a fresh one without a private ask drops what an
    earlier start kept. No fresh marker: what is kept stays as long as
    the cut-off watch of that very container is open, and goes once it
    is not (`close_cut_off_watch` takes it with the proof). Every start
    after the first has no marker left to read, and it dropped who asked
    while the watch was still open: a second start of `<n>` inside it,
    or `<n>_old`'s own after a refused take-back, and the take-back that
    followed told the Discord channels (delta audit over F13). Without
    any of it the take-back after a reboot told them what a private
    /selfupdate kept from them (delta audit over F12).

    A fresh private ask where the log has no id yet (the helper's `docker
    run -d` has not written it): where the helper runs, I am the new
    container it is about to write, and who asked is kept under my own
    id (`own_id`, `helper_base`: the name its `_updater` hangs on). The
    private ask was lost there, and a take-back after a reboot in that
    window went to every channel. Never raises."""
    path = _watch_reply_path(config)
    try:
        cid = cut_off_watch(config)
        if (fresh and not cid and own_id and helper_base
                and isinstance(reply_to, dict) and reply_to
                and helper_running(helper_base) is True):
            cid = own_id
        if fresh and cid and isinstance(reply_to, dict) and reply_to:
            from container_store import atomic_write_json
            atomic_write_json(path, {"id": cid, "reply_to": reply_to})
        elif not fresh and cid and watch_reply(config, cid) is not None:
            pass
        elif os.path.exists(path):
            os.unlink(path)
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not keep who asked for the self-update "
              f"(non-fatal): {e}")


def watch_reply(config, cid):
    """Who asked for the self-update whose watch of `cid` was cut off,
    as a start inside it kept it (`keep_watch_reply`); None when nobody
    asked in private, or what was kept is about another container."""
    try:
        with open(_watch_reply_path(config), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not same_container(data.get("id"), cid):
        return None
    reply = data.get("reply_to")
    if isinstance(reply, dict) and reply:
        return reply
    return None


def marker_reply(config):
    """Who asked in private, from a self-update marker no start has read
    yet, when it belongs to the self-update whose watch was cut off: it
    was written before the helper's log was last written, and less than
    an hour before. Read, never removed (the start's `main` takes it).
    None for anything else. main reads the marker's private ask only
    for an hour, and a host that came back later took a private
    /selfupdate back on every Discord channel (delta audit over F13).
    Every start that gets past its pair check takes the marker away, so
    one still there is the newest self-update's; the times tie it to
    the log."""
    path = getattr(config, "selfupdate_marker_file", None)
    log = getattr(config, "selfupdate_helper_log", None)
    if not path or not log:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        ts = float((data or {}).get("ts"))
        logged = os.path.getmtime(log)
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    # A few seconds of slack: the marker's time is Docksentry's clock,
    # the log's the file system's.
    if not (-5 <= logged - ts < 3600):
        return None
    reply = data.get("reply_to")
    if isinstance(reply, dict) and reply:
        return reply
    return None


def close_cut_off_watch(config):
    """The pair a cut-off watch left is settled: its log goes, printed
    once, and so does who asked. A later `<n>_old` finds no proof then
    (`cut_off_watch`). True when both are gone afterwards, False where
    one stays (a data directory that is read-only: the proof is still
    there, and whoever says it is settled must not). Never raises."""
    path = getattr(config, "selfupdate_helper_log", None)
    gone = True
    for p in (path, _watch_reply_path(config)):
        if not p or not os.path.exists(p):
            continue
        try:
            if p == path:
                with open(p, encoding="utf-8", errors="replace") as f:
                    print("Self-update helper log, its watch cut off:\n"
                          + f.read().strip()[-900:])
            os.unlink(p)
        except OSError as e:
            gone = False
            print(f"Could not clear the cut-off self-update watch "
                  f"(non-fatal): {e}")
    return gone


#: How often an update held by `wait_while_watching` asks again.
WATCH_POLL = 5


def _own_name_local(run=None):
    """Our own container's name, asked of the local backend; None where
    that does not answer. Through the same resolver as everything else
    (`UpdateChecker.resolve_own`); $HOSTNAME by itself only as the last
    resort, and not when the resolver found several that fit."""
    if run is None:
        import container_backend
        local = container_backend.default_backend()
        run = local.run
    ref = ""
    try:
        from update_checker import UpdateChecker
        ref, ambiguous = UpdateChecker.resolve_own(run)
    except Exception:                                       # noqa: BLE001
        ambiguous = False
    if not ref and not ambiguous:
        try:
            from update_checker import UpdateChecker
            ref = UpdateChecker.own_env_hostname()
        except Exception:                                   # noqa: BLE001
            ref = ""
    if not ref:
        return None
    try:
        r = run(["inspect", "--format", "{{.Name}}", ref], timeout=10)
    except Exception:                                       # noqa: BLE001
        return None
    name = (getattr(r, "stdout", "") or "").strip().lstrip("/")
    return name if getattr(r, "returncode", 1) == 0 and name else None


def _local_cli():
    """The local backend's CLI name ("docker" where it cannot be told)."""
    try:
        import container_backend
        return getattr(container_backend.default_backend(), "cli_binary",
                       None) or "docker"
    except Exception:                                       # noqa: BLE001
        return "docker"


def _local_run():
    import container_backend
    return container_backend.default_backend().run


def old_beside_running(run, own_name):
    """True when I am `<n>_old` and `<n>` runs: two Docksentry on one
    data, and a self-update from here would pull and swap beside it.
    False for everything else, the daemon not answering included: nothing
    is refused on a guess."""
    if not own_name or not own_name.endswith("_old") or len(own_name) <= 4:
        return False
    base = own_name[:-4]
    try:
        r = run(["inspect", "--format", "{{.State.Running}}", base],
                timeout=10)
    except Exception:                                       # noqa: BLE001
        return False
    return (getattr(r, "returncode", 1) == 0
            and (getattr(r, "stdout", "") or "").strip().lower() == "true")


#: The watch `wait_while_watching` holds for, across its calls: the
#: helper log it read (`(mtime, length)`; by `build_script`, the helper
#: writes nothing after the new container's id until its verdict, but for
#: `HELPER_OUTSIDE_LINE`: that line changes the pair, so `since` starts
#: again once, and a hold over several calls can last one more
#: HEALTH_WAIT_MAX + 120 s after an outside restart; the cap of each call
#: still holds) and
#: `mono()` when the first call held for it. The cap counted per call, so a helper left running
#: held every update and every dependent recreate for the whole cap again
#: (review of 1391caf).
_HELD = {"log": None, "since": 0.0}


def wait_while_watching(config, own_name=None, run=None, sleep=None,
                        clock=None, mono=None):
    """Hold an update of any other container while a self-update helper
    still watches the version that runs here; the seconds it waited.

    With AUTO_SELFUPDATE the new version started its deferred pass 3 s
    after it booted, inside the helper's watch. Rolled back for
    `unhealthy` minutes later, it was killed mid-recreate, and the start
    it rolled back to read that recreate's journal as a finished swap
    (pre-tag audit of 3.0, P02). Every update goes through
    `UpdateChecker.update_container`, which asks here first, and the
    deferred pass asks before it starts. So does
    `UpdateChecker.recreate_dependent`, which the restart-dependents
    button reaches without an update.

    The helper log is read first, and the daemon only asked where the log
    has the watch line and no verdict (`helper_still_watching`): an
    install that never self-updated pays no call for it. Then the daemon
    comes first, as in `helper_watching`: while it says the helper runs,
    this holds, however old the log looks. The age of the log decided
    before the daemon was asked, by the wall clock, so a log older than
    HEALTH_WAIT_MAX + 120 s — or a clock that jumped forward — let an
    update go ahead beside a helper that still watched (delta audit of
    3.0). The age only counts where the daemon does not answer. A
    helper that has no data directory to write its log to is not
    waited for. Never longer than HEALTH_WAIT_MAX + 120 s, or 2 x
    HEALTH_WAIT_MAX while the daemon says the helper runs, by the time
    slept and by `mono`, a clock that does not jump — counted once for
    one watch, from the first call that held for it (`_HELD`), not again
    on every call; never raises."""
    import time as _time
    path = getattr(config, "selfupdate_helper_log", None)
    if not path:
        return 0
    sleep = sleep or _time.sleep
    clock = clock or _time.time
    mono = mono or _time.monotonic
    waited = 0
    try:
        while True:
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    text = f.read()
                mtime = os.path.getmtime(path)
            except OSError:
                text, mtime = "", 0.0
            # The watch line and no verdict, whatever its age.
            if not helper_still_watching(text, mtime, now=mtime):
                break
            own = own_name() if callable(own_name) else own_name
            if own is None:
                own = _own_name_local(run)
            running = helper_running(own, run)
            if not helper_still_watching(text, mtime, now=clock(),
                                         running=running):
                break
            if _HELD["log"] != (mtime, len(text)):
                _HELD.update(log=(mtime, len(text)), since=mono())
            began = _HELD["since"]
            # The helper's own watch is HEALTH_WAIT_MAX of sleeps plus
            # the time its checks take, so it can outlast
            # HEALTH_WAIT_MAX + 120 s (measured: a 900 s wait against a
            # 1020 s cap). As long as the daemon says it runs the hold
            # goes up to twice HEALTH_WAIT_MAX; without that answer the
            # cap stays where it was.
            cap = (2 * HEALTH_WAIT_MAX if running is True
                   else HEALTH_WAIT_MAX + 120)
            if waited >= cap or mono() - began >= cap:
                print(f"Update held for {waited} s while a self-update "
                      f"still checks the new version — going ahead "
                      f"({int(mono() - began)} s since the first hold for "
                      f"this watch)")
                break
            if not waited:
                print("Update held: a self-update is still checking that "
                      "the new version stays up; waiting for it")
            sleep(WATCH_POLL)
            waited += WATCH_POLL
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not tell whether a self-update still watches "
              f"(non-fatal, going ahead): {e}")
    if waited:
        print(f"Update held {waited} s for the self-update check")
    return waited


class HelperStillWatching(RuntimeError):
    """`_prepare_helper` found `<own>_updater` running: a helper still
    watches the version a self-update brought, and removing it would
    leave that self-update without a verdict."""


def helper_not_begun(text):
    """True for a helper log of a swap that has not begun: no line at
    all, or the prep line and after it nothing but the helper's own
    policy lines (`after_prep`). The helper's shell opens the log before
    its first `sleep`, so it is there and empty for the helper's first
    seconds."""
    if prep_line(text)[0]:
        return len(after_prep(text)) == 0
    return (text or "").strip() == ""


def take_helper_log(path, wait_for_helper=True, helper=None):
    """The helper's log, read and removed — "" when there is none.

    Since F8 the new version runs while the helper still watches it,
    and with our image's healthcheck an `unhealthy` verdict takes three
    minutes or more: the new version reaches its start long before.
    When that start took the log, the helper went on writing the reason
    and the new container's last lines into the removed file, and the
    rolled-back start found nothing (measured in the F8 review: an
    empty log for `unhealthy`, `exited` and `restarted`). So with
    `wait_for_helper` a log the helper is still writing stays where it
    is, and "" comes back. The rolled-back start passes False: by then
    the helper has written everything.

    `helper`: a function that says whether the helper runs
    (`helper_running`: True, False, None for no answer). It is asked
    only about a log of a swap that has not begun (`helper_not_begun`),
    and while the daemon says the helper runs that log stays too; an
    empty one also where the daemon gives no answer. A log with the prep
    line and no answer goes here; the start's `helper` counts the pair
    check's own look for that case (main.py, `_helper_now`).
    Somebody restarted the old version from outside in the helper's
    first seconds; its start took the still empty log for one nobody
    writes, removed it, and the helper wrote the whole swap and its
    watch into the removed file (measured on Docker 29.10.2, 22.12.2026:
    gone 0.46 s after that start, the helper running, never back). The
    new version then had no watch that named it, and `<n>_old` no proof
    to take back with after a reboot. A log that is past the helper's
    stop is not asked about: what a helper in its last step wrote (a
    refused rename, a failed create) is read at the start it brought
    back, as before."""
    if not path or not os.path.exists(path):
        return ""
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    if wait_for_helper and helper_still_watching(
            text, os.path.getmtime(path)):
        return ""
    if wait_for_helper and helper is not None and helper_not_begun(text):
        runs = helper()
        # No answer: only a log with no line at all is left here. One
        # with the prep line is the pair check's, which knows whose line
        # it is and has the start keep the log (`unknown`, C7).
        if runs is True or (runs is None and not text.strip()):
            return ""
    os.unlink(path)
    return text


def peek_helper_log(path):
    """The helper's log as it is, left where it is — "" when there is
    none or it cannot be read."""
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


#: How long a new container without a healthcheck verdict has to run,
#: without a single restart, before the helper counts it as up and
#: removes `<name>_old` (F8).
ALIVE_SECONDS = 30

#: The least and the most the helper waits for a healthcheck to say
#: `healthy` or `unhealthy`; in between it is sized from the check's
#: own timings (`health_wait`).
HEALTH_WAIT_MIN = 120
HEALTH_WAIT_MAX = 900

#: What the helper asks the new container every two seconds: running,
#: restarts, when it started, and its health — `none` for no
#: healthcheck. Docker leaves `.State.Health` out then; Podman's compat
#: API hands it over with an empty status (measured 01.12. through
#: docker:cli on both), so both read as `none`.
LIFE_FORMAT = ("{{.State.Running}} {{.RestartCount}} {{.State.StartedAt}} "
               "{{if .State.Health}}{{if .State.Health.Status}}"
               "{{.State.Health.Status}}{{else}}none{{end}}"
               "{{else}}none{{end}}")
HEALTH_FORMAT = LIFE_FORMAT[LIFE_FORMAT.index("{{if"):]

#: What `stays_up` asks: the status word first (Docker says `restarting`
#: there during a restart loop's pause), then what LIFE_FORMAT asks.
#: StartedAt is RFC 3339 through the Docker API and has spaces through
#: the Podman CLI, so it is read as everything between the count and
#: the last word.
STAY_FORMAT = "{{.State.Status}} " + LIFE_FORMAT[LIFE_FORMAT.index(
    "{{.RestartCount}}"):]


#: How long `stays_up(..., come_up=)` gives a container that is not
#: running yet to come up, at a boot. My choice, not measured: what I
#: measured is that `podman start --all` starts in the order the
#: containers were made, about 90 ms apart (six busybox, Podman 4.9.3,
#: 03.12.2026) — `<n>`, the newest, comes last.
COME_UP_SECONDS = 60


def stays_up(run, name, *, seconds=ALIVE_SECONDS, interval=2, clock=None,
             sleep=None, timeout=30, come_up=0, verdict=0, cut_off=False,
             unhealthy_ok=False):
    """Does `name` stay up? `(True, "")`, `(False, why)` or `(None,
    "noanswer")`, with `why` one of the helper's words (`VERDICTS`,
    `RESTARTED_OUTSIDE`, `NOT_STARTED`).

    Asked by the start, where the helper was cut off. Not the helper's
    rule (`_alive_check`), which, where the old container was healthy
    before the stop, waits up to `health_wait()` for a healthcheck's
    verdict, and wants a RestartCount of 0: this one watches for
    `seconds` and no longer (unless `verdict`, below). Up when, over the
    whole of that window, every look reads `running` with RestartCount
    and StartedAt as at the first look and a healthcheck that is not
    `unhealthy`.
    `healthy` ends nothing early: a loop whose check passes inside each
    short life read as up at its first look (delta audit over F12). A
    check still `starting` at the end is no verdict, so such a container
    counts as up here where the helper would have waited longer. Any
    look that is not `running` (`restarting` included) is not up, and
    so is "no such container". A look the daemon does not answer is not
    known.

    `come_up` seconds: a container not running yet (anything but
    `running` or `restarting`) gets that long to come up before it is
    not up (`exited`); the window starts at its first `running` look.
    At a boot `<n>_old` can look before the daemon has started `<n>`,
    and took back a new version nobody had judged (review of e458cf2).

    `verdict` seconds: a healthcheck still `starting` at the end of the
    window is looked at further, every look as above, until it says
    `healthy` (up) or `unhealthy` (not up), at most until that long after
    the window began; one that says neither by then is up. That is the
    helper's rule where the old container was healthy, minus its early
    `healthy`: `<n>` watching itself (`single_instance._settle_when_up`)
    ended the proof after the half minute, while Docksentry's own check
    (60 s interval) was still `starting` (delta audit over F14).

    `unhealthy_ok`: a healthcheck that says `unhealthy` does not end the
    watch as `unhealthy`: it ends as up once the window is over (C9; a
    death or a restart inside the window still counts). For the case where the old container
    was itself still `starting` before the stop: nobody knows whether it
    would ever have passed its own check, and a compose file with a check
    that never passes would otherwise lose every good version. A death,
    a restart or a missing container on the way there still count.

    A restart from outside (`docker restart`: a new StartedAt, the count
    unchanged — measured on Docker 29.10.2 and Podman 4.9.4) is no crash:
    the first one starts the window again and is logged, a second one is
    not up, as `RESTARTED_OUTSIDE` (no verdict on the image). A look that
    is not running with the count unchanged is repeated once (a restart
    reads like that between its stop and its start), then it is
    `exited`.

    `cut_off`: the caller holds the proof of a cut-off watch, so this
    judges a version nobody has judged yet, at a boot. One rise of the
    RestartCount is forgiven (a failed first start; a `restarting` look
    with a count of 1 waits like `come_up`), the window starts again.
    The count starts at 0 at every daemon start and every start by hand
    (measured: Docker 29.10.2 reboot, Podman 4.9.4 stop/start), so a
    count of 2 or more at ANY look is two deaths in this life and
    `restarted` at once, before anything waits.

    One look was not enough. A container in a restart loop reads as
    `running`, Restarting false, for most of its life: measured on
    03.12.2026 with busybox `sleep 3; exit 1` and `--restart always`,
    sampled every half second for 40 s — Docker 29.5.3 47 of 80 looks
    `running` (the rest `restarting`, in the pauses), Podman 4.9.3 79 of
    80 (one `stopped`, never `restarting`). RestartCount and StartedAt
    changed at every crash on both.

    `run` is a backend's `run`; `clock` and `sleep` are passed in so a
    check can drive the time. The looks are bounded by their number as
    well, so a clock that does not move cannot hold this forever."""
    import time as _time
    clock = clock or _time.monotonic
    sleep = sleep or _time.sleep
    start = clock()
    first = None
    looks = 0
    most = int(seconds / max(interval, 0.001)) + 2
    most_verdict = int(verdict / max(interval, 0.001)) + 2
    waited, most_waits = 0, int(come_up / max(interval, 0.001)) + 1
    outside, gap, forgiven = False, False, False
    while True:
        looks += 1
        try:
            r = run(["inspect", "--format", STAY_FORMAT, "--type",
                     "container", name], timeout=timeout)
        except Exception as e:                              # noqa: BLE001
            print(f"Stays-up check of {name}: no answer ({str(e)[:200]})")
            return None, "noanswer"
        out = (getattr(r, "stdout", "") or "").strip()
        if getattr(r, "returncode", 1) != 0:
            from hostcheck import _gone
            said = f"{getattr(r, 'stderr', '') or ''}\n{out}"
            if _gone(said):
                return False, "gone"
            print(f"Stays-up check of {name}: no answer "
                  f"({said.strip()[:200]})")
            return None, "noanswer"
        parts = out.split()
        if len(parts) < 4:
            return None, "noanswer"
        status, count, health = parts[0], parts[1], parts[-1]
        started = " ".join(parts[2:-1])
        try:
            deaths = int(count)
        except ValueError:
            deaths = 0
        if cut_off and deaths >= 2:
            return False, "restarted"
        if status != "running":
            # Time to come up: a container the daemon has not started
            # yet, or (with the proof) one in the pause after its first
            # death.
            pause = cut_off and status == "restarting" and deaths <= 1
            if ((first is None and (pause or status != "restarting"))
                    or (first is not None and pause)):
                if clock() - start < come_up and waited < most_waits:
                    waited += 1
                    first = None
                    sleep(interval)
                    continue
            elif (first is not None and count == first[0] and not gap
                    and status != "restarting"):
                gap = True
                sleep(interval)
                continue
            if (cut_off and first is not None and status != "restarting"
                    and deaths <= 1 and count != first[0]
                    and clock() - start < come_up and waited < most_waits):
                waited += 1
                first = None
                sleep(interval)
                continue
            if (status in ("created", "configured")
                    and started.startswith("0001-01-01")):
                # Created and never started (`NOT_STARTED`), still so at
                # the end of the wait: not a verdict on its image.
                return False, NOT_STARTED
            return False, ("restarted" if status == "restarting"
                           else "exited")
        gap = False
        if first is None:
            first = (count, started)
            if waited:
                start, looks = clock(), 1
        elif count != first[0]:
            try:
                before = int(first[0])
            except ValueError:
                before = 0
            if deaths > before:
                # A rise: ONE is forgiven, the second is `restarted`.
                if not (cut_off and deaths <= 1) or forgiven:
                    return False, "restarted"
                forgiven = True
                print(f"Stays-up check of {name}: one restart after its "
                      f"start is forgiven — the window starts again.")
            else:
                # A fall is a restart from outside (`podman restart` sets
                # the count back to 0): it counts with the other outside
                # restarts, once, and no death after it is forgiven again.
                if not cut_off:
                    return False, "restarted"
                if outside:
                    return False, RESTARTED_OUTSIDE
                outside = True
                print(f"Stays-up check of {name}: restarted from outside, "
                      f"not by a crash — the window starts again.")
            first = (count, started)
            start, looks = clock(), 1
        elif started != first[1]:
            if outside:
                return False, RESTARTED_OUTSIDE
            outside = True
            print(f"Stays-up check of {name}: restarted from outside, not "
                  f"by a crash — the window starts again.")
            first = (count, started)
            start, looks = clock(), 1
        if health == "unhealthy" and not unhealthy_ok:
            return False, "unhealthy"
        # `unhealthy` with `unhealthy_ok` is no end on its own: a death or
        # a restart inside the window still counts, as it does for the
        # helper. It is up when the window is over, like any other state.
        if clock() - start >= seconds or looks >= most:
            if health == "unhealthy":
                print(f"Stays-up check of {name}: its check says "
                      f"unhealthy, but the old version was still "
                      f"starting before the stop — nobody knows whether "
                      f"it would ever have passed; kept, not rolled back.")
            if (health == "starting" and clock() - start < verdict
                    and looks < most_verdict):
                sleep(interval)
                continue
            return True, ""
        sleep(interval)


def health_wait(*healthchecks):
    """Seconds the helper gives a healthcheck to reach a verdict: the
    start period, one interval more than Docker needs to call it
    unhealthy, the check's own timeout and half a minute — at least
    `HEALTH_WAIT_MIN`, at most `HEALTH_WAIT_MAX`. Each argument is a
    `Config.Healthcheck` block (nanoseconds, Docker's defaults where
    unset) or None; the longest wins. Ours (60 s, 10 s, 3 retries)
    gives 280 s."""
    wait = HEALTH_WAIT_MIN
    for hc in healthchecks:
        test = (hc or {}).get("Test") or []
        if not test or test[0] == "NONE":
            continue
        try:
            sec = lambda k, d: float(hc.get(k) or d) / 1e9   # noqa: E731
            interval = sec("Interval", 30e9)
            need = (sec("StartPeriod", 0)
                    + (int(hc.get("Retries") or 3) + 1) * interval
                    + sec("Timeout", 30e9) + 30)
        except (TypeError, ValueError):
            continue
        wait = max(wait, need)
    return int(min(wait, HEALTH_WAIT_MAX))


def _alive_check(qname, note_path, version, image, wait, alive, rollback,
                 image_id="", reply_to=None):
    """The part of the helper script between `docker run -d` and
    `docker rm <name>_old` (F8): it watches the new container and rolls
    back when it does not stay up.

    `run -d` answers as soon as the container exists. Until F8 the
    script removed `<name>_old` right then, and a new version that died
    three seconds later left nothing to go back to (measured on ad61870
    against Docker 29.5 and Podman 4.9: `_old` gone in all three cases,
    an exit after 3 s, the same with `--restart unless-stopped`, and a
    healthy one).

    Every two seconds, up to `wait`: not running → `exited`; a restart
    or another start time → `restarted` (a restart loop reads as
    running most of the time, its count does not); the healthcheck
    says `unhealthy` → `unhealthy`; it says `healthy` → up. Without a
    healthcheck, or when the old container was not healthy before the
    stop (`h0`, so a check that already failed on the old version does
    not decide against the new one), it is up after `alive` seconds.
    Where the old container was still `starting` (`h0`), the watch is the
    one for `healthy`, up to the first verdict, so a death or a restart
    on the way there rolls back; but `unhealthy` ends it as kept, once
    the `alive` seconds are over (a death inside them still rolls back):
    nobody knows whether the old one would ever have passed its check, and a
    compose file whose check never passes would otherwise lose every
    good version pressed within the first minute, with the image refused
    until a newer one.
    A check that never reaches a verdict within `wait` does not decide
    either: running without a restart is up. I have not seen such a
    check; a runtime that runs no healthchecks would leave every one at
    `starting`, and a rollback on every update would be worse than the
    alive rule.

    An inspect that fails is asked once more for the daemon's words.
    "No such container/object" is a verdict, `gone`. Anything else is no
    answer: the finding is "not known" (`noanswer`) until the next look
    answers, and a wait that ends there is not up. A failed inspect used
    to keep the look before it, so a new container that answered once
    and was then removed — or a daemon that stopped answering — ran out
    the wait as up, and the helper removed `<name>_old`, the only copy
    left (pre-tag audit of 3.0, P14/P33).

    Not up: the reason and the new container's last log lines go to
    the helper log, the note for the next start goes to `note_path`
    (before the old one is started again, so its start finds it), then
    the rollback. The note names `image_id` (the automatic self-update
    leaves that image alone afterwards) and `reply_to`, who asked in
    private: when the new version got as far as its start, that start
    consumed the self-update marker, and the start rolled back to would
    otherwise announce the rollback in the Discord channels (F8
    review)."""
    life = shlex.quote(LIFE_FORMAT)
    ident = shlex.quote("{{.Id}}")
    note = ""
    # The note is JSON written by printf: only what cannot break out of
    # its quotes goes in.
    safe = lambda s: s if re.fullmatch(r"[\w.:/@+-]*", s or "") else ""  # noqa: E731
    version, image, image_id = safe(version), safe(image), safe(image_id)
    if note_path:
        keys = ['"version": "%s"', '"image": "%s"']
        args = [shlex.quote(version), shlex.quote(image)]
        if image_id:
            keys.append('"image_id": "%s"')
            args.append(shlex.quote(image_id))
        keys.append('"reason": "%s"')
        args.append('"$why"')
        # Who asked goes in as JSON made here, as an argument: printf
        # takes `%s` arguments as they are, and json.dumps escapes
        # whatever the mapping holds.
        if isinstance(reply_to, dict) and reply_to:
            keys.append('"reply_to": %s')
            args.append(shlex.quote(json.dumps(reply_to, ensure_ascii=True)))
        fmt = shlex.quote("{" + ", ".join(keys) + "}\\n")
        note = (f"{{ printf {fmt} {' '.join(args)} > "
                f"{shlex.quote(note_path)}; }} 2>/dev/null; ")
    return (
        "w=0; wa=0; ob=0; nr=0; why=noanswer; s0=; "
        f"while [ $w -lt {int(wait)} ]; do "
        "sleep 2; w=$((w+2)); "
        f"if ! s=$(docker inspect --type container -f {life} {qname} "
        "2>/dev/null); then "
        f"e=$(docker inspect --type container -f {ident} {qname} "
        "2>&1 >/dev/null); "
        'case "$e" in *"o such container"*|*"o such object"*) '
        "why=gone; break;; esac; "
        "why=noanswer; continue; fi; "
        "set -- $s; "
        # Not running with the count unchanged: one look is repeated, an
        # outside `docker restart` reads like this between its stop and
        # its start. A death moves the count.
        'if [ "$1" != true ]; then '
        'if [ "$2" = 0 ] && [ $nr = 0 ]; then nr=1; why=exited; continue; fi; '
        'why=exited; break; fi; '
        "nr=0; "
        '[ -n "$s0" ] || s0=$3; '
        'if [ "$2" != 0 ]; then why=restarted; break; fi; '
        # A new StartedAt with the count unchanged is somebody's restart
        # from outside: the first one starts the window again, the
        # second one rolls back as before, under a reason of its own
        # that refuses nothing (`RESTARTED_OUTSIDE`).
        'if [ "$3" != "$s0" ]; then '
        f'if [ $ob = 1 ]; then why={RESTARTED_OUTSIDE}; break; fi; '
        f'ob=1; s0=$3; wa=$w; echo {shlex.quote(HELPER_OUTSIDE_LINE)}; fi; '
        "why=; "
        'if [ "$h0" = healthy ] && [ "$4" != none ]; then '
        'if [ "$4" = healthy ]; then break; fi; '
        'if [ "$4" = unhealthy ]; then why=unhealthy; break; fi; '
        # An old container that was still `starting` before the stop: the
        # same watch up to the first verdict, so a death or a restart on
        # the way there rolls back. `unhealthy` ends it as kept, not as a
        # rollback: nobody knows whether the old one would ever have
        # passed its check.
        # (Only after the half minute: before it a death still rolls
        # back, as it does where the old one was healthy or none.)
        'elif [ "$h0" = starting ] && [ "$4" != none ]; then '
        'if [ "$4" = healthy ]; then break; fi; '
        f'if [ "$4" = unhealthy ] && [ $((w-wa)) -ge {int(alive)} ]; '
        'then break; fi; '
        f"elif [ $((w-wa)) -ge {int(alive)} ]; then break; fi; "
        "done; "
        'if [ -n "$why" ]; then '
        'if [ "$why" = noanswer ]; then '
        f'echo "{HELPER_NOANSWER_LINE} ($why) — '
        'reverting to the previous one"; '
        'else echo "Selfupdate: the new container did not stay up ($why) — '
        'reverting to the previous one"; fi; '
        f"docker logs --tail 30 {qname} 2>&1; "
        f"{note}"
        f"{rollback}; exit 1; fi; "
        f"echo {shlex.quote(HELPER_KEPT_LINE)}"
    )


def build_script(name, run_parts, image, stop_timeout=60, cmd_parts="",
                 note_path=None, version="", wait=HEALTH_WAIT_MIN,
                 alive=ALIVE_SECONDS, image_id="", reply_to=None,
                 connects=(), own_id="", policy=""):
    """Shell run by the helper container to swap Docksentry's image.

    `stop_timeout` is `DOCKER_STOP_TIMEOUT`, and it is here because
    it was missing. A bare `docker stop` uses Docker's own default of
    **ten seconds** and then sends SIGKILL — which is what killed
    @NotRetarded's instance with exit 137 mid-update (#62), while the
    update itself reported success.

    Every other stop in this project was moved onto
    `_lifecycle_timeout()` in v2.8.3 after @famewolf hit exactly this
    on slow containers. This one was missed, in the same way the
    `rename` calls were missed in that release and had to be fixed
    again in 2.8.4. Shutting *ourselves* down is not faster than
    shutting anything else down: the web server, the scheduler and
    the Discord gateway all have to come to a stop first.

    Recovery net (#43, @LeeNX): if the recreate `docker run` fails — e.g. a
    flag the runtime rejects, seen on rootless Podman — the old
    `stop && rename && run && rm` chain left Docksentry DEAD (renamed to
    `_old`, stopped, no new container). The run is now guarded: on failure
    we remove any partial new container, rename `_old` back and start it,
    so the bot survives on the previous version. `rm _old` runs only after
    a successful run, so a failed *cleanup* can't roll back a good update.

    And only once the new container has shown it stays up (F8,
    `_alive_check`): up to `wait` seconds for a healthcheck verdict,
    `alive` seconds without one. A new version that does not stay up is
    rolled back the same way, and `note_path` gets the note the next
    start reads (`version`, `image` and `image_id` name what did not
    come up, `reply_to` who asked in private).

    The new container is created, hung into every further network of the
    old one (`connects`: `(network, arguments of its `network connect`)`,
    the primary network is on the create) and started, always in that
    form: `docker run -d` brought back the primary network only (Docker)
    or none of the named ones (Podman), and one shape is one to test.
    The id is in the log before the start (the log is the proof of a
    cut-off watch). A connect that fails is a line in the log
    (`HELPER_NETWORK_LINE`) and no rollback: the new version says which
    network is missing. A create or a start that fails is the rollback.

    Before it stops anything the helper writes the old container's id
    (`own_id`) and its owner's restart policy (`policy`) into its log
    (`HELPER_PREP_LINE`). Where that policy is `unless-stopped` the old
    container gets `always` before the stop: from the stop until the new
    container runs nothing else brings Docksentry back if the helper dies
    there (a reboot, a daemon restart), and `unless-stopped` set on a
    stopped container does nothing at the next daemon start, `always`
    does (measured on Docker and Podman for the beta.3 plan). That is
    all it does: a helper killed after its stop WITHOUT a reboot or a
    daemon restart (the OOM killer) leaves Docksentry down until the
    daemon starts again; neither Docker nor Podman restarts a container
    that was stopped by hand before then. The `always` stays on the
    stopped old container through the whole watch, beside the new one
    that runs: a reboot in the watch brings both up, the new one stops
    the old one at once (`single_instance`), and a new version that dies
    before its own start code runs is taken back by the old one. When
    the owner's policy came back right after the new container's start,
    such a version left no Docksentry at all after a reboot (measured on
    Docker 29.10.2, Podman 4.9.4 and 5.8.9, 21.12.2026). The owner's
    policy goes back once the watch kept the new version, before the
    remove of the old one (a remove that fails leaves it on that
    policy), and on every way back after the old one is started again: a
    refused stop, a refused rename, a create or start that failed, a
    verdict against the new version. A helper that dies in the watch
    leaves the `always` for the new version's start to settle
    (`single_instance`).
    A refusal (Podman 4.9 has no `update --restart`) is a log line
    (`HELPER_POLICY_LINE`), nothing more. `always`, `no` and `on-failure`
    are left as their owner set them. The new container is created with
    the owner's policy (it is in `run_parts`, read before the helper
    ran). Every `update` goes to the old container's id, never a name.
    """
    # Quote the container name and image before they land in the `sh -c`
    # script (run_parts is already shlex-quoted by the caller). Docker
    # restricts names/tags to safe characters so shlex.quote is normally
    # a no-op here, but quoting keeps the script robust and consistent
    # with the run-arg handling. `{qname}_old` concatenates fine in sh:
    # an unquoted name stays `ds_old`; a quoted one becomes `'x'_old`,
    # which the shell joins into a single token.
    qname = shlex.quote(name)
    qimage = shlex.quote(image)
    # Already quoted by the caller, like run_parts. Empty for the normal
    # case where the image's own entrypoint is what runs.
    _tail = f" {cmd_parts}" if cmd_parts else ""
    _line_q = shlex.quote(HELPER_NETWORK_LINE)
    _connect = "".join(
        f"nc=$(docker {' '.join(shlex.quote(a) for a in args)} 2>&1) || "
        f"{{ printf '%s %s: %s\\n' {_line_q} {shlex.quote(net)} "
        f"\"$(printf %s \"$nc\" | tr '\\n' ' ')\"; "
        f"printf '%s %s: %s\\n' {shlex.quote(HELPER_NETWORK_CMD_LINE)} "
        f"{shlex.quote(net)} "
        f"{shlex.quote(' '.join(shlex.quote(a) for a in args))}; }}; "
        for net, args in (connects or ()))
    _pid = own_id if re.fullmatch(r"[0-9a-f]{12,64}", own_id or "") else ""
    _pol = policy if re.fullmatch(r"[a-z-]+", policy or "") else ""
    _prep = (f"printf '%s %s %s\\n' {shlex.quote(HELPER_PREP_LINE)} {_pid} "
             f"{_pol or 'none'}; " if _pid else "")
    _lend = bool(_pid) and _pol == "unless-stopped"

    def _policy(to):
        # The old container's policy, by its id; a refusal is a line.
        return (f"pu=$(docker update --restart={to} {_pid} 2>&1 >/dev/null)"
                f" || printf '%s %s to %s: %s\\n' "
                f"{shlex.quote(HELPER_POLICY_LINE)} {_pid} {to} "
                f"\"$(printf %s \"$pu\" | tr '\\n' ' ')\"")
    _arm = f"{_policy('always')}; " if _lend else ""
    _back = _policy(_pol) if _lend else ""
    # After the old container's start: only when that start went through.
    # A start the daemon refused leaves the old one stopped on the `always`
    # it was lent, which brings it back at the next daemon start
    # (measured for the beta.3 plan, `unless-stopped` does not); the owner's
    # policy on a stopped container would be worth nothing. `{ ...; }`
    # keeps the refusal line of `_policy` from running on a failed start.
    _then_back = f" && {{ {_back}; }}" if _back else ""
    rollback = (
        f"docker rm -f {qname} 2>/dev/null; "
        f"docker rename {qname}_old {qname} 2>/dev/null; "
        f"docker start {qname}{_then_back}"
    )
    # Two failure points, not one. The rollback above covers a failed
    # `docker run`. It does NOT cover a failed `docker rename`, and that
    # is the more dangerous of the two: `rename` fails when `_old`
    # already exists from an interrupted run, the `&&` chain then stops
    # BEFORE the `run`, and the `||` rollback hangs off the run — so it
    # never executes. Docksentry is left stopped, unrenamed, with
    # nothing to bring it back. Dead until someone notices.
    #
    # So: clear any stale backup first, which removes the cause; and if
    # the rename fails anyway, start back up what we just stopped
    # rather than leaving the chain to die quietly. Same defect and the
    # same fix as the container recreate path (watchtower#1101,
    # ouroboros#19/#20).
    #
    # Between the run and the removal of `_old`, the new container has
    # to show it stays up (F8, `_alive_check`); the old one's health is
    # read before it is stopped, so a check that was failing already
    # does not decide.
    alive_check = _alive_check(qname, note_path, version, image, wait,
                               alive, rollback, image_id=image_id,
                               reply_to=reply_to)
    # Kept: the owner's policy goes back onto the old container before its
    # remove, so a remove that fails leaves it on that policy, not on the
    # `always` it was lent. The remove is not forced: an old container
    # that runs at this moment (the daemon started it in the watch, under
    # `live-restore`) is refused and stays; its own start has it stopped
    # (`single_instance`), and the next self-update removes it. A forced
    # remove would take a running Docksentry on the helper's word alone.
    _keep = (f"{{ {_back}; docker rm {qname}_old; }}" if _back
             else f"docker rm {qname}_old")
    return (
        f"sleep 3; "
        f"docker rm -f {qname}_old >/dev/null 2>&1; "
        f"h0=$(docker inspect --type container -f "
        f"{shlex.quote(HEALTH_FORMAT)} {qname} "
        f"2>/dev/null); "
        f"{_prep}{_arm}"
        f"docker stop -t {stop_timeout} {qname} || "
        + (f"{{ {_back}; exit 1; }}; " if _back else "exit 1; ") +
        f"{{ docker rename {qname} {qname}_old || "
        f"{{ echo 'Selfupdate backup failed — restarting unchanged'; "
        f"docker start {qname}{_then_back}; exit 1; }}; }} && "
        f"{{ echo {shlex.quote(HELPER_WATCH_LINE)}; "
        f"printf '%s %s\\n' {shlex.quote(HELPER_H0_LINE)} "
        f'"${{h0:-unknown}}"; '
        f"docker create {run_parts} {qimage}{_tail} || "
        f"{{ echo 'Selfupdate recreate failed — rolling back'; {rollback}; exit 1; }}; "
        f"{_connect}"
        f"docker start {qname} >/dev/null || "
        f"{{ echo 'Selfupdate recreate failed — rolling back'; {rollback}; exit 1; }}; }} && "
        f"{{ {alive_check}; }} && "
        f"{_keep}"
    )


def write_marker(ctx, image, reply_to=None, own_id=""):
    """Record that the imminent restart is a self-update so the next boot
    doesn't mislabel it as an external stop (#2, @famewolf).

    Writes to `ctx.config.selfupdate_marker_file` on the persistent data
    dir (survives the container recreate). Best-effort — a failure only
    costs a cosmetic "external restart" line, never the update itctx.

    NB: this MUST read the path off `ctx.config` (the app Config), not
    off the docker-inspect dict that the selfupdate callers pass around as
    their local `config` — that dict has no such attribute, and the bug
    where the marker write silently `AttributeError`-ed for every
    self-update (manual *and* auto) since v1.26.2 was exactly that mixup.

    `own_id`: the id of the container that writes it (`by`). The marker
    is the new container's to read; the one that wrote it leaves it
    alone while the swap has not begun (`marker_waits`).
    """
    try:
        import time as _time
        from container_store import atomic_write_json
        atomic_write_json(ctx.config.selfupdate_marker_file,
                          {"image": image, "ts": _time.time(),
                           **({"by": own_id} if own_id else {}),
                           **({"reply_to": reply_to} if reply_to else {})})
    except Exception as e:
        print(f"Could not write selfupdate marker (non-fatal): {e}")


def marker_waits(config, own_id, helper_base):
    """True where the self-update marker is one my own container wrote
    (`by` is `own_id`) for a swap that has not begun: the helper
    `<helper_base>_updater` runs, or the daemon does not say, and its log
    has nothing past its prep line (`after_prep`; no line at all before
    it). Somebody restarted me from outside in the helper's first
    seconds. The marker stays then: the new container's start reads it.
    Read away here, that start took the helper's stop of me for a stop
    from outside, and said so beside "updated". The line was seen live
    on Docker 29.10.2, Podman 4.9.4 and 5.8.9 (21.12.2026); that this
    read is its cause I drove in the stood-in start, not live.

    False for everything else, and the start reads the marker as before:
    one another container wrote (I am the new one), one that names
    nobody (a version before this wrote it), no helper (it died, no
    swap comes), a log past the stop (a swap rolled back to me). Never
    raises."""
    try:
        path = getattr(config, "selfupdate_marker_file", None)
        if not path or not own_id:
            return False
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        by = data.get("by") if isinstance(data, dict) else None
        if not by or not same_container(by, own_id):
            return False
        if helper_running(helper_base) is False:
            return False
        text = peek_helper_log(
            getattr(config, "selfupdate_helper_log", None)) or ""
        if prep_line(text)[0]:
            return not after_prep(text)
        return not text.strip()
    except Exception:                                       # noqa: BLE001
        return False


def host_docker_socket(config):
    """Resolve the HOST path of the Docker/Podman socket this container
    talks to, from our own inspect Mounts. The self-update helper runs
    as a *separate* container and must mount the SAME host socket —
    hardcoding `/var/run/docker.sock` breaks rootless Podman / custom
    socket paths where the real host socket lives elsewhere (e.g.
    `/run/user/1002/podman/podman.sock` mapped to `/var/run/docker.sock`
    inside the container; #43, @LeeNX). Falls back to
    `/var/run/docker.sock` when it can't be determined."""
    inside = "/var/run/docker.sock"
    dh = os.environ.get("DOCKER_HOST", "")
    if dh.startswith("unix://"):
        inside = dh[len("unix://"):] or inside
    mounts = config.get("Mounts") or []
    for m in mounts:
        if m.get("Destination") == inside and m.get("Source"):
            return m["Source"]
    for m in mounts:
        if m.get("Destination") in ("/var/run/docker.sock", "/run/docker.sock") and m.get("Source"):
            return m["Source"]
    return "/var/run/docker.sock"


def no_data_mount(ctx, inspect_config):
    """True where nothing is mounted at our data directory: the helper
    gets no place for its log then (`save_history`'s `no_helper_log`).
    A context with no data directory counts as none."""
    return not host_mount_source(
        inspect_config, getattr(ctx.config, "data_dir", "") or "")


def host_mount_source(inspect_config, dest):
    """Host source path of the bind/volume mounted at container path
    `dest`, from our own inspect dict, or None. Lets the self-update
    helper mount the SAME host directory Docksentry uses for a path
    (e.g. /data) so it can leave output where the next boot reads it."""
    for m in (inspect_config.get("Mounts") or []):
        if m.get("Destination") == dest and m.get("Source"):
            return m["Source"]
    return None
