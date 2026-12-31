"""Picking up after Docksentry itself was killed.

Two things the next boot can say that the dying process could not.

**An update was in flight.** The rollback that guards every other failure
during a recreate lives in an `except` handler, and a SIGKILL raises
nothing — the process is simply gone. The container is left stopped and
renamed to `<name>_old`, and until now nobody looked for it. A user's
service could stay down indefinitely with no notification at all.
@NotRetarded's Docksentry exited 137 during an update and he only found out
because a third-party monitor told him (#2).

Recovery works from a journal written before the rename, not from the
`_old` suffix. Someone may legitimately run a container called `foo_old`,
and renaming theirs would be a worse bug than the one being fixed.

**The previous run ended badly.** The exit marker is only written on
SIGTERM/SIGINT; a hard kill writes nothing. The old code read an absent
marker as "first boot or unclean kill — we can't prove which" and stayed
silent. That was true when it was written and is not any more: since
v2.0.0 every successful start records its version, so a state file with no
exit marker beside it is a hard kill, provably.
"""

import hashlib
import json
import os
import subprocess
import time

#: Older than this and we no longer trust the journal to describe the
#: current state of the world — someone has had a day to intervene, and
#: renaming a container back on the strength of a stale note would be
#: worse than leaving it. Reported rather than acted on beyond this.
INFLIGHT_TRUST_SECONDS = 24 * 3600


def inflight_path(config, host=None):
    """The journal file for `host`'s update in flight.

    One per host since P1. Until then there was one file for every host,
    and with hosts updating side by side the second recreate overwrote
    the first one's note and the first one to finish deleted the other's:
    a kill in that window left a container stopped and renamed with no
    note to bring it back. The local host keeps the file it always had,
    so a single-host install reads and writes exactly what it did."""
    path = getattr(config, "inflight_file", "")
    if not path or host in (None, "", "local"):
        return path
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in host)
    root, ext = os.path.splitext(path)
    return f"{root}.{safe}{ext}"


def kept_path(config, host, name):
    """Where a note that must outlive the update goes: one file per
    container (F1 review).

    `inflight_path` is one file per host, rewritten by the next recreate
    on that host and deleted when it ends. That is right for the window
    it covers, and wrong for a note the failed update leaves for the next
    start (`<name>` stopped as `<name>_old`, the link gone): the next
    pass, a tap or "Update all" on the same host wrote over it and
    deleted it, long before any restart (measured on 8d996d6)."""
    path = getattr(config, "inflight_file", "")
    if not path:
        return ""
    safe = lambda v: "".join(                               # noqa: E731
        c if c.isalnum() or c in "-_." else "_" for c in str(v))
    root, ext = os.path.splitext(path)
    return f"{root}.kept.{safe(host or 'local')}.{safe(name)}{ext}"


def said_path(config, host, name):
    """Where the start remembers that it named `<name>_old` beside
    `<name>` as the container an update started from (`_said_both`):
    one file per container, beside the notes, under a name that does not
    start like the journal's, so nothing that looks for notes takes it
    for one."""
    path = getattr(config, "inflight_file", "")
    if not path:
        return ""
    safe = lambda v: "".join(                               # noqa: E731
        c if c.isalnum() or c in "-_." else "_" for c in str(v))
    # The two parts joined by a dot read the same for host `nas` with
    # `lan.web` and host `nas.lan` with `web`, and `safe` maps different
    # characters to one: the digest of the exact pair keeps them apart.
    # (Measured: both pairs gave `said_original.nas.lan.web.json`.)
    pair = hashlib.sha1(
        f"{host or 'local'}\0{name}".encode("utf-8")).hexdigest()[:10]
    return os.path.join(os.path.dirname(path) or ".",
                        f"said_original.{safe(host or 'local')}."
                        f"{safe(name)}.{pair}.json")


def _said_both(config, host, name, old_name):
    """Remember that this start named `old_name` beside `name` and is
    about to drop the note. Never raises; True where it is on disk.

    The note was the only thing that said `old_name` is an original and
    not debris, and the start drops it once it has said so (the hold
    ends with that message). The Status page's leftover card then
    offered `docker rm` for it, as a stopped copy of a container that
    updated successfully: on a Web-only install the one notice anybody
    sees (the start's message reaches only the log there: main.py hands
    it to the log and to `boot_announce`, which has no channel on such
    an install; read from the code, not measured), about the one copy
    that may have worked. The page reads this (`said_original`); a later
    update of `name` that ends with it running drops it (`drop_said`)."""
    try:
        from container_store import atomic_write_json
        atomic_write_json(said_path(config, host, name),
                          {"host": host or "local", "name": name,
                           "old_name": old_name, "ts": time.time()})
        return True
    except Exception as e:                                  # noqa: BLE001
        print(f"Recovery: could not remember {old_name} beside {name} "
              f"(non-fatal): {e}")
        return False


def _said_then_clear(config, host, path, name, old_name):
    """`_said_both`, then the note goes: in that order. The note is the
    other thing that says `old_name` is an original and not debris;
    cleared first, a write that failed (a full disk) left nothing, and
    the Status page offered `docker rm` for what may be the only copy
    that worked (audit of beta.2, read from the code, then forced with a
    write that raises). Where the marker cannot be written the note
    stays, and the next start says it again."""
    if _said_both(config, host, name, old_name):
        clear_inflight(config, host, path)
        return True
    print(f"Recovery: the note for {name} stays for the next start")
    return False


def said_original(config, host, name):
    """The `<name>_old` a start named beside `name` on `host`
    (`_said_both`), or ""."""
    rec = read_inflight(config, path=said_path(config, host, name))
    if not isinstance(rec, dict) or rec.get("name") != name or (
            (rec.get("host") or "local") != (host or "local")):
        return ""
    return str(rec.get("old_name") or f"{name}_old")


def drop_said(config, host, name):
    """Forget what `_said_both` remembered for `name` on `host`."""
    clear_inflight(config, path=said_path(config, host, name))


def kept_paths(config, host=None):
    """The kept notes (`kept_path`) that name `host`, read from their
    content: a file name cannot tell host `a` from host `a.b`.

    Never the host's own journal. A host named `kept` journals to
    `update_inflight.kept.json`, which starts like a kept note, and was
    read twice at start (F1 review, read)."""
    path = getattr(config, "inflight_file", "")
    if not path:
        return []
    root, ext = os.path.splitext(path)
    folder, prefix = os.path.split(root + ".kept.")
    try:
        files = sorted(os.listdir(folder or "."))
    except OSError:
        return []
    want = host or "local"
    journal = inflight_path(config, want)
    out = []
    for f in files:
        if not (f.startswith(prefix) and f.endswith(ext)):
            continue
        p = os.path.join(folder, f)
        if journal and os.path.abspath(p) == os.path.abspath(journal):
            continue
        rec = read_inflight(config, path=p) or {}
        if (rec.get("host") or "local") == want:
            out.append(p)
    return out


def read_inflight(config, host=None, path=None):
    path = path or inflight_path(config, host)
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f) or None
    except (ValueError, OSError):
        return None


def clear_inflight(config, host=None, path=None):
    try:
        path = path or inflight_path(config, host)
        if path and os.path.exists(path):
            os.unlink(path)
    except OSError:
        pass


def _hand_on_legacy_note(config):
    """Move a note for a remote host out of the local journal into that
    host's own (`inflight_path`). Never raises.

    Until P1 every host wrote its note into the one file the local host
    reads now, with the host in it. A version from before was killed
    mid-swap of `web @nas`, the next start is this one: the note was read
    as the local host's and acted on against the local daemon — a local
    `web_old` renamed to `web` and started, or "nothing to do" and the
    note deleted while `web` stayed stopped as `web_old` on nas (measured
    on f413747). Moved, the host's own walk below finds it. A host that
    is no longer managed keeps it in its file until it is again; a host
    that already has a note of its own keeps that one and this stays."""
    try:
        local = inflight_path(config, None)
        rec = read_inflight(config, None)
        if not rec:
            return
        host = rec.get("host")
        if not isinstance(host, str) or host in ("", "local"):
            return
        target = inflight_path(config, host)
        if not target or os.path.abspath(target) == os.path.abspath(local):
            return
        if os.path.exists(target):
            print(f"Recovery: the local journal holds a note for host "
                  f"{host}, which has one of its own — both are left as "
                  f"they are")
            return
        os.replace(local, target)
        print(f"Recovery: a note for {rec.get('name') or '?'} @{host} from "
              f"an earlier version moved to that host's journal")
    except Exception as e:                                  # noqa: BLE001
        print(f"Recovery: could not hand on an earlier version's note "
              f"(non-fatal): {e}")


#: The clock and the sleep the "stays up" watch of a finished swap uses
#: (`selfupdate.stays_up`); None is the real ones. A check sets them, so
#: it does not wait ALIVE_SECONDS per note.
CLOCK = None
SLEEP = None


def recover_interrupted_updates(config, hosts, t=None):
    """`recover_interrupted_update` for every managed host, each with
    its own journal and its own backend (P1). Returns the messages, one
    per line; "" when there is nothing to say. Never raises."""
    out = []
    _hand_on_legacy_note(config)
    for h in hosts or ():
        # One wait per host that does not answer, not one per note: each
        # note listed the host again, so a dead host with k kept notes
        # cost k+1 timeouts at start (F1 review). Only the failure is
        # remembered; a host that answers is listed afresh for each note,
        # because the one before may have renamed or removed something.
        lost = []

        def names(backend=h.backend, lost=lost):
            if lost:
                raise lost[0]
            try:
                return _names(backend)
            except Exception as e:                          # noqa: BLE001
                lost.append(e)
                raise
        # The host's journal first, then each note a failed update kept
        # for this start (`kept_path`).
        for path in [None] + kept_paths(config, h.name):
            try:
                msg = recover_interrupted_update(config, h.backend, t,
                                                 host=h.name, path=path,
                                                 names=names)
            except Exception as e:                          # pragma: no cover
                msg = ""
                print(f"Recovery check for {getattr(h, 'name', '?')} "
                      f"failed (non-fatal): {e}")
            if msg:
                out.append(msg)
    return "\n".join(out)


def recover_interrupted_update(config, backend, t=None, host=None,
                               path=None, names=None):
    """Finish or report an update that was cut off mid-swap.

    `host` names whose journal to read (`inflight_path`), `path` a
    kept note instead (`kept_path`); `backend` must be that host's.
    `names` lists its containers (default: ask `backend`). Returns a
    user-facing message, or "" when there is nothing to say. Never
    raises: this runs on the startup path and a failure here must not
    stop Docksentry from coming up.
    """
    rec = read_inflight(config, host, path)
    if not rec:
        return ""
    _of = rec.get("host")
    if (path is None and host in (None, "", "local")
            and isinstance(_of, str) and _of not in ("", "local")):
        # Another host's note in the local journal, one that
        # `_hand_on_legacy_note` could not move: never acted on against
        # this host's daemon, and not deleted either.
        print(f"Recovery: the local journal holds a note for host {_of}; "
              f"left alone")
        return ""
    name = rec.get("name") or ""
    old_name = rec.get("old_name") or f"{name}_old"
    if not name:
        clear_inflight(config, host, path)
        return ""
    # A cleanup that waits for the updates hears of it, as it does of an
    # update's own rollback: this starts, renames or removes `name`.
    # `main` starts the scheduler, Discord and the Web UI before it comes
    # here (the order in main.py, read on 25.12.2026, not driven), so a
    # cleanup can be asked for while this runs.
    import cleanup_queue
    with cleanup_queue.touching(backend, name):
        return _recover(config, backend, t, host, path, names, rec, name,
                        old_name)


def _recover(config, backend, t, host, path, names, rec, name, old_name):
    """`recover_interrupted_update` once its note names a container."""

    def _t(key, **kw):
        if t is None:
            return key
        return t(key, **kw)

    age = note_age(rec)

    # Which `web` it was, on an install where every host may have one.
    label = name if host in (None, "", "local") else f"{name} @{host}"

    try:
        present = names() if names else _names(backend)
    except Exception as e:                                  # noqa: BLE001
        # The host does not answer yet — a NAS coming up slower than
        # Docksentry after a power cut. Nothing was touched, so the note
        # stays for the next boot. Until the P1 review it was deleted
        # here, and no later boot looked again (measured on c896381).
        # Said as what happened (F1): nothing tried, the host did not
        # answer, the next start tries again. It used to share "could
        # not be restored automatically, it needs a hand" with a rename
        # that was tried and failed. The CLI's words go to the log.
        print(f"Recovery of {label}: the host did not answer, the note "
              f"stays for the next start ({str(e)[:200]})")
        # Past a day "the next start tries again" is no longer true: no
        # later start starts or renames anything on a note that old
        # (`_kept_alone`, `recovery_stale`). A host that never answers
        # again — its socket proxy was the container that got stopped —
        # said it at every start, for good (srv30, 06.12.2026).
        if age > INFLIGHT_TRUST_SECONDS:
            return _t("recovery_host_unreachable_old", name=label)
        return _t("recovery_host_unreachable", name=label, old=old_name)

    try:
        live = name in present
        # An update cut off at or right after the stop never sent its
        # rename (`rename_sent` False): a `<name>_old` there is an earlier
        # run's, not this one's backup. Counted as one, it made the start
        # say "the new one may never have started" where no new one
        # existed and `<name>` was the user's current container (review
        # of af4aff3, measured). It is left alone either way.
        backup = old_name in present and rec.get("rename_sent") is not False

        if (live and backup and path
                and _is(backend, old_name, rec.get("backup_id"))):
            # A later update, cut before its rename, carried an earlier
            # note over (`_carry_over`): `old_name` is that earlier
            # update's backup, the original, and `name` its new one —
            # whose Id this note has as `id`, so the branch below took it
            # for "the rename never happened" and said `name` needs a
            # hand, without naming the original beside it (review of
            # 3a7ffd0, measured with the stand-in daemon of
            # test_rollback_flap.py). Both stay, said as both.
            #
            # Except where `name` ran before that later update (`ran`)
            # or runs now: "the new one may never have started" is not
            # true of it, and the update message promised a restart
            # within a day looks again. Said as both, `name` stayed
            # stopped where the stop went through (review of 84e1219,
            # measured with the same stand-in). So `name` as
            # `_kept_alone` has it — started again, or found running —
            # with `old_name` named beside it, since the earlier note
            # that would have named it was carried into this one.
            if rec.get("ran") is True or _runs(backend, name) is True:
                # Written before `_kept_alone` clears the note, like the
                # others; kept only where the note went. Where the write
                # failed (a full disk) `_kept_alone` still starts `name`
                # but leaves the note, so one of the two stays on disk.
                marker = _said_both(config, host, name, old_name)
                said = _kept_alone(config, backend, rec, age, label, _t,
                                   host, path, keep_note=not marker)
                if not marker and said:
                    # The note stayed; the next start names `old_name`.
                    return said
                if marker and read_inflight(config, host, path):
                    # The note stays (no answer); the next start says it.
                    drop_said(config, host, name)
                    return said
                if not said:
                    return _t("recovery_kept_running_beside", name=label,
                              old=old_name)
                return (f"{said} "
                        f"{_t('recovery_old_beside', name=label, old=old_name)}")
            _said_then_clear(config, host, path, name, old_name)
            return _t("recovery_kept_both", name=label, old=old_name)

        if live and backup and path and _is(backend, name, rec.get("id")):
            # Both names, and `name` is still the container the update
            # started from: its rename never happened, and `old_name` is
            # an earlier run's (the daemon cannot rename onto a name in
            # use). Said "the new one may never have started" and left
            # `name` stopped (F7, measured with the stand-in daemon of
            # test_rollback_flap.py). Looked at alone instead.
            return _kept_alone(config, backend, rec, age, label, _t,
                               host, path)

        if (live and backup and path and rec.get("failed") is True
                and _is(backend, old_name, rec.get("id"))):
            # The update's new container failed — refused, unhealthy or
            # on the old image — and the rollback did not finish: the
            # host did not say whether `old_name` was there, or would not
            # rename it back. `old_name` is the container the update
            # started from (same Id), `name` the new one. The start said
            # "cut off when its host stopped answering … the new one may
            # never have started" here (review of 616c382). Both stay;
            # said as it was.
            _said_then_clear(config, host, path, name, old_name)
            return _t("recovery_rollback_unfinished", name=label,
                      old=old_name)

        if live and backup and path:
            # A kept note: the host stopped answering mid-update, and
            # `docker run` may have reached the daemon before it did —
            # Docker carries on after we stop waiting. So `name` holding
            # the name proves nothing here: it may be a new container that
            # was created and never started, and the backup the only copy
            # that ran. The branch below deleted it without a word (F1
            # review, measured with a stand-in that creates `name` and then
            # drops the link). Both stay; the user picks.
            _said_then_clear(config, host, path, name, old_name)
            return _t("recovery_kept_both", name=label, old=old_name)

        if live and not backup and path:
            return _kept_alone(config, backend, rec, age, label, _t,
                               host, path)

        if live:
            # The swap completed; we died afterwards, or the container was
            # restored by hand. Nothing to repair.
            #
            # The backup, though, is ours and is now certainly stale — we
            # wrote the note that says so. This used to leave it, on the
            # stated grounds that "the cleanup grace period owns" it,
            # which is not true of anything: `cleanup_images` prunes
            # images, and `_prune_old_backups` deletes backup DIRECTORIES
            # on disk. Nothing in the process has ever removed a leftover
            # `<name>_old` CONTAINER. So every update whose process died
            # after the swap left one behind for good, and @LeeNX found
            # three of them and reasonably concluded his containers were
            # not updating (#56).
            #
            # Only when `name` stays up (`selfupdate.stays_up`: half a
            # minute running, no restart, not unhealthy — not the
            # self-update helper's rule (`_alive_check`), which, where the
            # old container was healthy before the stop, takes a first
            # `healthy` as up and otherwise waits for a healthcheck's
            # verdict; without a healthcheck, or an old one that was not
            # healthy, both watch the same half minute): that is the
            # best sign the swap finished and the backup is not the copy
            # someone still needs — not a proof; a new container can
            # still die later.
            # "`name` is there" was taken for it, and
            # the journal is cleared only after the health wait, which runs
            # for minutes: Docksentry killed inside it (a reboot, a stop
            # timeout, a self-update rolled back) left a new `name` that
            # exited, crash-loops or was only created, and this removed the
            # original in silence (pre-tag audit of 3.0, P09, measured with
            # the stand-in daemon of test_rollback_flap.py). P09 asked one
            # look at `.State.Status`, and a restart loop reads `running`
            # for most of its life (delta audit of 3.0; measured on Docker
            # 29.5.3 and Podman 4.9.3, `stays_up`), as does a running new
            # container whose healthcheck says `unhealthy`. So this
            # watches for ALIVE_SECONDS. Otherwise both stay, said
            # as for a kept note; no answer keeps the note for the next
            # start. And only the name from our own in-flight note
            # — this never goes looking for `*_old` containers in general,
            # because a container someone else named that way is theirs.
            if backup:
                import selfupdate
                up, _why = selfupdate.stays_up(backend.run, name,
                                               clock=CLOCK, sleep=SLEEP)
                if up is None:
                    print(f"Recovery of {label}: the host did not say "
                          f"whether {name} runs, the note stays for the "
                          f"next start")
                    _keep_for_next_start(config, host, path, name)
                    return _t("recovery_host_unreachable", name=label,
                              old=old_name)
                if not up:
                    _said_then_clear(config, host, path, name, old_name)
                    return _t("recovery_new_not_running", name=label,
                              old=old_name)
                backend.rm(old_name, force=True, timeout=30)
            clear_inflight(config, host, path)
            return ""

        if not backup:
            # Neither name exists. Something removed both, and inventing a
            # container here would be guesswork.
            clear_inflight(config, host, path)
            return _t("recovery_gone", name=label)

        if age > INFLIGHT_TRUST_SECONDS:
            # Old enough that the operator has had time to act. Say so;
            # do not move their containers around on a day-old note.
            clear_inflight(config, host, path)
            return _t("recovery_stale", name=label, old=old_name)

        # A rename that did not come back with exit 0 is looked at once
        # (F7 Nachtrag). Any non-zero exit read as "could not be
        # restored" and the note went — also where the link dropped after
        # the rename went through (Docker's exit 1 with ssh's 255 in its
        # words, Podman's 125 with its own, `hostcheck.link_lost`) or the
        # answer timed out: `name` was back, stopped, and nothing looked again
        # (measured with the stand-in daemon of test_rollback_flap.py).
        try:
            r = backend.rename(old_name, name, timeout=15)
            done = getattr(r, "returncode", 1) == 0
        except subprocess.SubprocessError as e:
            print(f"Recovery of {label}: the rename back got no answer "
                  f"({str(e)[:200]})")
            done = False
        if not done:
            try:
                now = _names(backend)
            except Exception as e:                          # noqa: BLE001
                # Sent, and not known whether it happened: the note
                # stays, as a kept note, so the next start finds `name`
                # (and starts it) or `old_name` (and tries again). Left
                # in the host's journal, a `name` found there alone reads
                # as a finished swap and the note goes in silence.
                print(f"Recovery of {label}: no answer whether the rename "
                      f"back happened, the note stays ({str(e)[:200]})")
                _keep_for_next_start(config, host, path, name)
                return _t("recovery_restore_unanswered", name=label,
                          old=old_name)
            if not (name in now and old_name not in now):
                clear_inflight(config, host, path)
                return _t("recovery_failed", name=label, old=old_name)
        # "Restored and started" only where the start said so (F7), or
        # one look after a start that did not come back with exit 0. A
        # start the daemon refused read as a running container; one that
        # got no answer said `old_name` could not be restored, after it
        # had been (both measured with the stand-in daemon of
        # test_rollback_flap.py).
        try:
            s = backend.run(["start", name], timeout=60)
            ok = getattr(s, "returncode", 1) == 0
            why = str(getattr(s, "stderr", "") or "")
            timed_out = False
        except subprocess.SubprocessError as e:
            ok, why = False, str(e)
            timed_out = isinstance(e, subprocess.TimeoutExpired)
        if not ok:
            runs = _runs(backend, name)
            # After a start that timed out only "it runs" counts, as in
            # the update's rollback (`_start_and_look`).
            ok = runs is True
            if not ok and (runs is None or timed_out):
                print(f"Recovery of {label}: restored, the start got no "
                      f"answer ({why[:200]})")
                clear_inflight(config, host, path)
                return _t("recovery_restored_start_unanswered", name=label)
            if not ok:
                print(f"Recovery of {label}: restored, the start was "
                      f"refused ({why[:200]})")
                clear_inflight(config, host, path)
                return _t("recovery_restored_not_started", name=label)
        clear_inflight(config, host, path)
        return _t("recovery_restored", name=label)
    except Exception as e:                                  # pragma: no cover
        clear_inflight(config, host, path)
        return _t("recovery_failed", name=label, old=old_name) + f" ({e})"[:120]


def note_age(rec):
    """Seconds since the note `rec` was written. A note without `ts` (or
    with `ts` 0 or None) counts from the epoch, so it is older than any
    limit; one whose `ts` is not a number reads as 0, just written
    (measured). Checked against `INFLIGHT_TRUST_SECONDS` here, where a
    later update carries a kept note over (`_carry_over`), and before an
    update clears a `<name>_old` a kept note points to
    (`_kept_backup`)."""
    try:
        return time.time() - float(rec.get("ts") or 0)
    except (TypeError, ValueError):
        return 0


def _kept_alone(config, backend, rec, age, label, _t, host, path,
                keep_note=False):
    """A kept note, and only `<name>` there (or an earlier run's
    `<name>_old` beside it, `rename_sent` False): the update was cut off
    before its rename reached the daemon — at the rename, right after the
    stop, at the stop, or before the stop arrived, with `<name>` still
    running.

    The update message promised that a restart looks again. This used to
    fall into "the swap completed": the note went without a word and
    `<name>` stayed stopped (last F1 review, measured on a1c6a85). Now the
    note goes in silence only when `<name>` runs. Stopped, and running
    before the update by the note, it is started again within a day and
    that is said; otherwise it is said that it needs a hand.

    A host that stops answering in here keeps the note: at the inspect
    that is said as at the listing, at the start that a start was sent
    and got no answer.

    A non-zero exit is not always the daemon's answer: the link can fail
    fast (Docker's exit 1 with ssh's 255 in its words, Podman's 125 with
    its own, `hostcheck.link_lost`). Read as one, an inspect the link refused
    made a running `<name>` "left stopped … started again", and a start
    that went through before the link dropped made it "not started again
    — it needs a hand" while it ran (review of ad61870, measured with
    the stand-in daemon of test_rollback_flap.py). So the inspect counts
    only as the daemon's answer (`_running`), and a start that did not
    come back with exit 0 is looked at once, as in the update's rollback
    (`_start_and_look`)."""
    name = rec.get("name") or ""

    def drop_note():
        if not keep_note:
            clear_inflight(config, host, path)

    runs = _running(backend, name)
    if runs is True:
        drop_note()
        return ""
    if runs is None:
        print(f"Recovery of {label}: the host did not say whether it runs, "
              f"the note stays for the next start")
        # Past a day the next start tries nothing on this note (see the
        # same choice at the listing above), so it is not promised.
        if age > INFLIGHT_TRUST_SECONDS:
            return _t("recovery_host_unreachable_old", name=label)
        return _t("recovery_host_unreachable", name=label)
    if rec.get("ran") is True and age <= INFLIGHT_TRUST_SECONDS:
        try:
            r = backend.run(["start", name], timeout=60)
        except subprocess.TimeoutExpired as e:
            # The start was sent and may have reached the daemon, so not
            # "nothing was tried" (review of af4aff3). The note stays; the
            # next start finds it running and drops it, or tries again.
            print(f"Recovery of {label}: the start got no answer, the note "
                  f"stays for the next start ({str(e)[:200]})")
            return _t("recovery_kept_start_unanswered", name=label)
        if getattr(r, "returncode", 1) == 0:
            drop_note()
            return _t("recovery_kept_started", name=label)
        runs = _running(backend, name)
        if runs is True:
            drop_note()
            return _t("recovery_kept_started", name=label)
        if runs is None:
            print(f"Recovery of {label}: the start came back with exit "
                  f"{getattr(r, 'returncode', '?')} and the host did not "
                  f"say whether it runs, the note stays for the next start")
            return _t("recovery_kept_start_unanswered", name=label)
    drop_note()
    return _t("recovery_kept_stopped", name=label)


def _running(backend, name):
    """Does `name` run, by the daemon's own answer? True; False, also
    where the daemon says there is no such container; None where the
    host does not say — no answer in time, or any other refusal (a link
    that fails fast: Docker exits 1 with ssh's 255 in its words, Podman
    125 with its own)."""
    try:
        r = backend.run(["inspect", "--format", "{{.State.Running}}", name],
                        timeout=30)
    except subprocess.SubprocessError as e:
        print(f"Recovery: no answer whether {name} runs ({str(e)[:200]})")
        return None
    if getattr(r, "returncode", 1) == 0:
        return (getattr(r, "stdout", "") or "").strip() == "true"
    from hostcheck import _gone
    said = (f"{getattr(r, 'stderr', '') or ''}\n"
            f"{getattr(r, 'stdout', '') or ''}")
    return False if _gone(said) else None


def _is(backend, name, cid):
    """Is `name` the container with Id `cid`? False where there is no
    Id to compare, or no answer."""
    if not cid:
        return False
    try:
        r = backend.run(["inspect", "--format", "{{.Id}}", name], timeout=30)
    except Exception:                                       # noqa: BLE001
        return False
    return (getattr(r, "returncode", 1) == 0
            and (getattr(r, "stdout", "") or "").strip() == cid)


def _runs(backend, name):
    """Does `name` run? True, False, or None when the host does not
    say."""
    try:
        r = backend.run(["inspect", "--format", "{{.State.Running}}", name],
                        timeout=30)
    except Exception:                                       # noqa: BLE001
        return None
    if getattr(r, "returncode", 1) != 0:
        return None
    return {"true": True, "false": False}.get(
        (getattr(r, "stdout", "") or "").strip())


def _keep_for_next_start(config, host, path, name):
    """Leave the note at `path` (the host's journal where None) as a kept
    note for `name` (`kept_path`), for the next start. Never raises."""
    try:
        if path:
            return
        src = inflight_path(config, host)
        dst = kept_path(config, host, name)
        if src and dst and os.path.exists(src):
            os.replace(src, dst)
    except OSError as e:
        print(f"Recovery: could not keep the note for {name} (non-fatal): "
              f"{e}")


def _names(backend):
    r = backend.ps(all=True, fmt="{{.Names}}", timeout=30)
    if getattr(r, "returncode", 1) != 0:
        raise RuntimeError("could not list containers")
    return {n for n in (r.stdout or "").split() if n}


def consume_marker(path, what):
    """Read a one-shot JSON marker and remove it. `None` if there is none.

    A marker that cannot be read is set aside as `<path>.damaged`, not
    left where it was. Left in place, it is read and refused again on
    every boot, and for the exit marker that is worse than noise: its
    mere presence tells `previous_run_died` the last run said goodbye,
    so a later SIGKILL went unreported until a clean stop overwrote it.
    Seen on a tester's box on 19.11.2026 (#63): a last_exit.json with a
    non-UTF-8 byte at position 86, where the file this program writes is
    82 bytes of ASCII.
    """
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError(f"expected an object, got {type(data).__name__}")
    except Exception as e:                              # noqa: BLE001
        try:
            os.replace(path, path + ".damaged")
            where = f"set aside as {os.path.basename(path)}.damaged"
        except OSError as e2:
            where = f"could not be moved aside either: {e2}"
        print(f"Could not read the {what} (non-fatal, {where}): {e}")
        return None
    try:
        os.unlink(path)
    except OSError as e:
        print(f"Could not remove the {what} (non-fatal): {e}")
    return data


def previous_run_died(config):
    """True when the last run was killed rather than asked to stop.

    The discriminator is the version state file: it is written on every
    successful start, so its presence proves a previous run existed, and
    the absence of an exit marker beside it proves that run never got to
    say goodbye. Neither alone is enough — which is why this was not
    reported before v2.0.0, when the state file did not exist.

    Called BEFORE the exit marker is consumed, so ordering matters.
    """
    state = getattr(config, "version_state_file", "")
    exit_marker = getattr(config, "last_exit_file", "")
    if not state or not exit_marker:
        return False
    return os.path.exists(state) and not os.path.exists(exit_marker)


#: How far back a start counts the hard-kill starts before it.
HARD_KILL_WINDOW = 3600


def _hard_kill_starts(path):
    """`(times, held)` of the counter. A missing or damaged file counts
    nothing; one that cannot be read raises."""
    if not os.path.exists(path):
        return [], False
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return [float(t) for t in data["starts"]], data["held"] is True
    except OSError:
        raise
    except Exception as e:                              # noqa: BLE001
        print(f"Could not read the hard-kill count, starting over: {e}")
        return [], False


def hard_kill_sentence(config, t, now):
    """What a start that found no stop recorded tells the channels at
    `now`: the plain sentence; from the third such start within an hour
    "this keeps happening", once; then "" until a start after a clean
    stop (`note_clean_stop`). That silence begins only with
    `note_hard_kill_said`, after the send. The log has its line every
    time. A count that cannot be read or written silences nothing."""
    print("The previous run ended without a clean shutdown: no stop was "
          "recorded.")
    path = getattr(config, "hard_kill_file", "")
    if not path:
        return t("startup_hard_kill")
    try:
        starts, held = _hard_kill_starts(path)
        recent = [s for s in starts if 0 <= now - s < HARD_KILL_WINDOW]
        key = "startup_hard_kill"
        if held:
            key = ""
        elif len(recent) >= 2:
            key = "startup_hard_kill_again"
        from container_store import atomic_write_json
        atomic_write_json(path, {"starts": recent + [now], "held": held})
    except Exception as e:                              # noqa: BLE001
        print(f"Could not keep the hard-kill count (non-fatal): {e}")
        return t("startup_hard_kill")
    return t(key) if key else ""


def note_hard_kill_said(config, t, sentence):
    """The send of `sentence` (`hard_kill_sentence`'s answer) has returned:
    if it was "this keeps happening", say nothing more from here on. Set
    before the send, a start that died in it silenced a sentence nobody
    had got. A send no channel answered counts as sent: the retry queue
    holds it in memory, and a death before the retry loses it."""
    path = getattr(config, "hard_kill_file", "")
    if not path or sentence != t("startup_hard_kill_again"):
        return
    try:
        starts, _held = _hard_kill_starts(path)
        from container_store import atomic_write_json
        atomic_write_json(path, {"starts": starts, "held": True})
    except Exception as e:                              # noqa: BLE001
        print(f"Could not keep the hard-kill count (non-fatal): {e}")


def note_clean_stop(config):
    """A start that finds the exit marker forgets the hard-kill count and
    the silence that came with it. Called before the marker is consumed."""
    marker = getattr(config, "last_exit_file", "")
    path = getattr(config, "hard_kill_file", "")
    if not marker or not path or not os.path.exists(marker):
        return
    try:
        if os.path.exists(path):
            os.unlink(path)
    except OSError as e:
        print(f"Could not clear the hard-kill count (non-fatal): {e}")
