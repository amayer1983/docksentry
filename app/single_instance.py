#!/usr/bin/env python3
"""Never two Docksentry on the same data (F11).

The self-update stops `<own>`, renames it to `<own>_old`, starts the new
version as `<own>` and has a `--rm` helper watch it before `<own>_old`
goes (F8). A host reboot or a Docker restart inside that watch kills the
helper. With `restart: always` (or Podman's boot unit for it) both
containers come back up, on the same data directory: both poll Telegram,
both schedule updates. Not with Docker's `unless-stopped`: the helper's
`docker stop` leaves `<own>_old` down at the next daemon start (measured
for the delta audit over F13 in a throwaway Docker-in-Docker, Docker
29.10.0; `always` brings it up), so then only `<own>` comes back, and nothing goes back on its own; a
`docker start <own>_old` by hand does what the restart would have.

So the start looks at its own pair first, before anything else runs:

- I am `<n>_old` and `<n>` runs and stays up (`selfupdate.stays_up`:
  ALIVE_SECONDS running, no restart, not unhealthy — not the helper's
  rule, which, where the old container was healthy before the stop and
  the new one has a healthcheck, takes a first `healthy` as up and
  otherwise waits for its verdict, and a check that gives none in time
  counts as up; otherwise it too watches ALIVE_SECONDS): I step down. My restart policy goes to `no`, a
  note for `<n>` goes into the data directory, and I exit. Where the
  daemon will not change the policy (Podman 4.9 has no `update
  --restart`, measured 02.12.2026) I have the daemon stop me instead,
  which a restart policy leaves alone until the next boot.
- I am `<n>_old`, `<n>` does not stay up, and the helper log shows its
  watch of this very `<n>` was cut off (`selfupdate.cut_off_watch`):
  I go back as the helper's rollback would have. `<n>` goes (its image
  stays), I take the name `<n>`, the automatic self-update leaves that
  image out, and the start says so — to who asked, privately where
  they asked in private. With that proof a `<n>` not running at my
  first look is watched too: it gets `selfupdate.COME_UP_SECONDS` to
  come up (at a boot the daemon may start it after me), and one that
  does not is not up. Without it nothing is touched and
  I start beside it, one log line (delta audit over F12: a `<n>_old`
  Podman kept came up at a later boot and took back a good `<n>`).
- I am `<n>` and `<n>_old` runs: its restart policy goes to `no` and it
  is stopped, never removed — it is the only copy of the version before.
  The start message says so.
- I am `<n>`, nothing watches, and the helper log still proves a cut-off
  watch of me: I watch myself the same way, and where the helper's log
  says the old one was healthy before the stop, with a healthcheck also
  until its first verdict (up to `selfupdate.HEALTH_WAIT_MAX`), as the
  helper would. When I stay up the proof
  goes. Until then the start leaves the log alone; a `<n>_old` started
  later can still go back. A helper that dies while I keep running (no
  restart of mine) leaves the proof until my next start.
- A helper still watching (`selfupdate.helper_watching`) is the normal
  window: nothing happens.
- A daemon that does not answer one of the questions: nothing happens,
  one log line. No stepping down on a suspicion.

Only the own pair on the local daemon, and only when the other one
keeps its data where I keep mine (the same mount under `DATA_DIR`): a
`<n>_old` on other data is somebody else's business.
"""
import json
import os
import signal
import subprocess
import time
import types

#: The note a stepped-down `<n>_old` leaves for `<n>`, in the data
#: directory: the only thing it writes there.
NOTE_NAME = "pair_stepped_down.json"

#: How old a note may be and still be said at the start of `<n>`.
NOTE_TRUST_SECONDS = 24 * 3600

#: The clock and the sleep of the "stays up" watch (`selfupdate.stays_up`);
#: None is the real ones. A check sets them.
CLOCK = None
SLEEP = None

#: How `<n>` watches itself after a start with an open proof
#: (`_settle_when_up`): None is a thread of its own. A check runs it in
#: place.
SPAWN = None


class _NoAnswer(Exception):
    """The daemon did not answer, or answered something I cannot read."""


def note_path(config):
    return os.path.join(getattr(config, "data_dir", "") or ".", NOTE_NAME)


def _inspect(run, name):
    """The inspect dict of `name`, None when the daemon says there is no
    such container; `_NoAnswer` for anything else."""
    try:
        r = run(["inspect", "--type", "container", name], timeout=10)
    except Exception as e:                                  # noqa: BLE001
        raise _NoAnswer(f"inspect {name}: {e}")
    if getattr(r, "returncode", 1) == 0:
        try:
            data = json.loads(r.stdout or "")
            return data[0]
        except (ValueError, IndexError, KeyError, TypeError) as e:
            raise _NoAnswer(f"inspect {name}: {e}")
    from hostcheck import _gone
    said = f"{getattr(r, 'stderr', '') or ''} {getattr(r, 'stdout', '') or ''}"
    if _gone(said):
        return None
    raise _NoAnswer(f"inspect {name}: {said.strip()[:200]}")


def _there(run, name):
    """Whether the daemon has a container called `name`; None when it
    does not answer."""
    try:
        return _inspect(run, name) is not None
    except _NoAnswer:
        return None


def _state(ins):
    st = (ins or {}).get("State") or {}
    return bool(st.get("Running")), bool(st.get("Restarting"))


def _data_home(ins, data_dir):
    """`(source, path below it)` of the mount that holds `data_dir` in
    `ins`, the deepest one; None when no mount holds it."""
    best = None
    for m in (ins or {}).get("Mounts") or []:
        src = m.get("Source") or m.get("Name") or ""
        if not src or not m.get("Destination"):
            continue
        dest = m["Destination"].rstrip("/") or "/"
        if data_dir == dest or data_dir.startswith(dest.rstrip("/") + "/"):
            if best is None or len(dest) > len(best[0]):
                best = (dest, src, data_dir[len(dest):].strip("/"))
    return None if best is None else (best[1], best[2])


def _name(ins):
    return ((ins or {}).get("Name") or "").lstrip("/")


def _write_note(config, name, old, restart_off, clock):
    from container_store import atomic_write_json
    atomic_write_json(note_path(config),
                      {"name": name, "old": old, "ts": clock(),
                       "restart_off": bool(restart_off)})


def take_note(config, name, clock=time.time):
    """The note a stepped-down `<name>_old` left, read and removed; None
    when there is none, it is about another pair, or older than
    NOTE_TRUST_SECONDS. A take-back whose rename got no answer either
    way names both names (`or_name`, `_left_for_next_start`)."""
    path = note_path(config)
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = None
    try:
        os.unlink(path)
    except OSError:
        pass
    if not isinstance(data, dict) or name not in (
            data.get("name"), data.get("or_name")):
        return None
    try:
        if clock() - float(data.get("ts")) > NOTE_TRUST_SECONDS:
            return None
    except (TypeError, ValueError):
        return None
    return data


def _keep_exit_marker(config):
    """Whether the previous run's exit marker is there now, and a
    function that puts it back as it was. Stopping `<n>_old` runs its
    shutdown, which writes the same file in the same data directory;
    without this the start read that stop as its own restart cause.

    A marker that isn't there proves nothing here: `<n>_old` ran on the
    same data, and its own start reads and removes the marker. After a
    clean reboot that brought it up first, that was the marker my
    shutdown wrote, and the start would report a hard kill that never
    happened. The caller says so instead of claiming one."""
    path = getattr(config, "last_exit_file", "") or ""
    try:
        with open(path, "rb") as f:
            before = f.read()
    except OSError:
        before = None

    def put_back():
        if not path:
            return
        try:
            if before is None:
                if os.path.exists(path):
                    os.unlink(path)
            else:
                with open(path, "wb") as f:
                    f.write(before)
        except OSError as e:
            print(f"Could not put the exit marker back (non-fatal): {e}")
    return before is not None, put_back


def check(config, backend=None, inspect_self=None, clock=time.time):
    """Look at my own pair and act. Returns what happened:

    - `{"step_down": True, ...}`: I am `<n>_old`, `<n>` runs; the caller
      exits.
    - `{"rolled_back": True, "name", "old", "renamed", "running", "new",
      "skipped", "why", "reply_to", ...}`: I was `<n>_old` and took the
      version back (`_take_back`). `renamed` False or None: I may still
      run as `<n>_old` (`running`). `reply_to`: who asked in private.
      Also the start after a take-back a stop cut short of its sentence:
      the note then holds the result (`_left_for_next_start`), and a
      rename nobody could confirm then is decided by the name I start
      under.
    - `{"take_back_refused": True, "name", "old", "new", ...}`: the same,
      but the daemon would not remove `<n>`; I start beside it as
      `<n>_old`.
    - `{"stopped": bool, "restart_off": bool, "name", "old"}`: I am `<n>`
      and found `<n>_old` running (or its note); `stopped` False means it
      still runs. `exit_unknown`: there was no exit marker, and with
      `<n>_old` up on the same data that is no proof of a hard kill.
      `old_ran`: `<n>_old` was up (not just its note), so its start may
      have rewritten the version file with its own version.
    - `settling`: I am `<n>`, the helper log proves a cut-off watch of
      me and nothing watches; I watch myself (`_settle_when_up`), and
      the caller leaves the helper log alone.
    - `{"unknown": True}`: the daemon did not answer, or the check
      failed: nothing known about the pair, so the caller leaves an open
      proof alone too (delta audit over F14).
    - `{}`: nothing to do.

    Never raises."""
    try:
        return _check(config, backend, inspect_self, clock)
    except _NoAnswer as e:
        print(f"Single-instance check: the daemon did not answer ({e}) — "
              f"starting normally.")
    except Exception as e:                                  # noqa: BLE001
        print(f"Single-instance check failed ({e}) — starting normally.")
    return {"unknown": True}


def _check(config, backend, inspect_self, clock):
    import container_backend
    if backend is None:
        backend = container_backend.default_backend()
    run = backend.run
    if inspect_self is None:
        from update_checker import UpdateChecker
        inspect_self = UpdateChecker.inspect_self
    me = inspect_self()
    if not me:
        raise _NoAnswer("no answer about my own container")
    mine = _name(me)
    if not mine:
        raise _NoAnswer("my own container has no name")
    data_dir = (getattr(config, "data_dir", "") or "").rstrip("/") or "/"
    home = _data_home(me, data_dir)

    def same_data(other):
        return home is not None and _data_home(other, data_dir) == home

    def watching(base):
        import selfupdate
        return selfupdate.helper_watching(config, base, run=run)

    if mine.endswith("_old") and len(mine) > 4:
        base = mine[:-4]
        other = _inspect(run, base)
        running, restarting = _state(other)
        import selfupdate
        # Proof that a self-update's watch of this very `<n>` was cut
        # off (`selfupdate.cut_off_watch`). Only with it do I take the
        # version back; with it, a `<n>` that is not running at the first
        # look is part of the watch too (delta audit over F12).
        proof = bool(other) and selfupdate.same_container(
            selfupdate.cut_off_watch(config), (other or {}).get("Id"))
        # Who asked, read now with the proof: `<n>` watching itself
        # (`_settle_when_up`) can end the proof during my watch and take
        # what it kept with it, and the take-back went to every channel
        # (delta audit over F14).
        asked = (selfupdate.watch_reply(config, (other or {}).get("Id"))
                 or selfupdate.marker_reply(config)) if proof else None
        if other and (running or restarting or proof) and same_data(other):
            if watching(base):
                return {}
            # One look at `<n>` was not enough: a restart loop reads as
            # running, not restarting, for most of its life (delta audit
            # of 3.0, measured on Docker 29.5.3 and Podman 4.9.3), and I
            # stepped down beside a `<n>` that did not stay up. Watched
            # now (`selfupdate.stays_up`). `<n>`'s own start stops me
            # meanwhile: as PID 1 I ignored its SIGTERM without a handler
            # and held its start up to the end of my watch, and my note
            # came after it had read the notes (delta audit over F12).
            before = _exit_on_term()
            try:
                # With proof, a `<n>` the daemon has not started yet at
                # a boot gets time to come up (review of e458cf2).
                up, why = selfupdate.stays_up(
                    run, base, clock=CLOCK, sleep=SLEEP,
                    come_up=selfupdate.COME_UP_SECONDS if proof else 0,
                    cut_off=proof)
                if up is False and proof:
                    # The stop stays heard through the take-back: the
                    # handler went back to the default right after the
                    # watch, and a stop from `<n>`'s next life that came
                    # in the take-back was ignored (delta audit over
                    # F13). `_take_back` says how it is heard there.
                    return _take_back(config, run, mine, base, other, why,
                                      me.get("Id"), asked)
            finally:
                _restore_term(before)
            if up is None:
                raise _NoAnswer(f"whether {base} stays up")
            if up:
                selfupdate.close_cut_off_watch(config)
                return _step_down(config, run, mine, base, clock)
            print(f"Single-instance check: I am {mine}, and {base} did not "
                  f"stay up ({why}), but nothing shows that a self-update "
                  f"watch of it was cut off — starting normally beside it, "
                  f"nothing touched.")
            return {}

    old = f"{mine}_old"
    other = _inspect(run, old)
    note = take_note(config, mine, clock)
    running, restarting = _state(other)
    if other and (running or restarting) and same_data(other):
        if watching(mine):
            return {}
        import selfupdate
        result = _stop_old(config, run, mine, old)
        # The pair is settled: a `<n>_old` that comes up again later (on
        # Podman its policy stays) finds no proof for a take-back. And a
        # note it left as its watch ended under this stop came after I
        # read the notes; this start says the stop (delta audit over F12).
        selfupdate.close_cut_off_watch(config)
        try:
            os.unlink(note_path(config))
        except OSError:
            pass
        return result
    # The proof of a cut-off watch of me, with no helper watching: I see
    # it through myself (`_settle_when_up`). It stayed in /data while
    # nothing ended it, and a `<n>_old` started by hand much later took
    # back a `<n>` that had run fine all along (delta audit over F13).
    # `settling`: the start leaves the helper log alone meanwhile. It took
    # one older than the helper's longest watch, and the proof went with
    # it while `<n>` was still looping.
    result = {}
    if note and note.get("name") != mine and other and (
            note.get("or_name") == mine):
        # Read under the other name of a rename nobody could confirm,
        # and the container under the first name is still there: the
        # rename did not happen, I am another `<n>`, it is not mine.
        note = None
    if note and isinstance(note.get("rolled_back"), dict):
        # A take-back a stop cut short of its sentence
        # (`_left_for_next_start`): said now, as it would have been.
        # It holds a remove with no answer too (`take_back_refused`).
        result = dict(note["rolled_back"])
        # Said now, done at an earlier start: not "at this start"
        # (delta audit over F14).
        result["before"] = True
        if result.get("rolled_back") and result.get("renamed") is None:
            # Nobody could tell then whether the rename went through;
            # the name I start under tells now (`running` is `<n>_old`
            # already).
            result["renamed"] = mine == result.get("name")
    elif note:
        result = {"stopped": True,
                  "restart_off": bool(note.get("restart_off")),
                  "name": mine, "old": note.get("old") or old}
    import selfupdate
    if selfupdate.same_container(selfupdate.cut_off_watch(config),
                                 me.get("Id")) and not watching(mine):
        result["settling"] = True
        (SPAWN or _spawn)(lambda: _settle_when_up(config, run, mine,
                                                  me.get("Id")))
    return result


def _spawn(fn):
    import threading
    threading.Thread(target=fn, name="pair-settle", daemon=True).start()


def _settle_when_up(config, run, mine, my_id):
    """I am `<n>`, started with the helper log's proof that its watch of
    me was cut off, and no helper watches: I watch myself as `<n>_old`
    would (`selfupdate.stays_up`), and by the helper's rule for the
    healthcheck: where the old container was healthy before the stop
    (`h0`, which the helper wrote into its log, `selfupdate.
    cut_off_health`), until my check's first verdict, up to
    `selfupdate.HEALTH_WAIT_MAX` (`verdict=`). Docksentry's own check
    runs every 60 s, so it was still `starting` at the end of the half
    minute, and a `<n>` that turned unhealthy after it had ended the
    proof (delta audit over F14). Otherwise the half minute, as the
    helper keeps a new version then: a Docksentry whose check never
    passes (SMTP alone gives healthcheck.py nothing to look at) waited
    for the verdict, read `unhealthy` and kept the proof at every start
    (delta audit 6 over F15). A log without `h0` (a helper from before
    F16) gets the half minute too. Up, the proof goes
    (`selfupdate.close_cut_off_watch`): a later `<n>_old` takes nothing
    back. Not up, no answer, or I die first: it stays, and `<n>_old` can
    still go back. Never raises."""
    import selfupdate
    try:
        h0 = selfupdate.cut_off_health(config)
        wait = selfupdate.HEALTH_WAIT_MAX if h0 == "healthy" else 0
        up, why = selfupdate.stays_up(run, mine, clock=CLOCK, sleep=SLEEP,
                                      verdict=wait)
        if up and selfupdate.same_container(selfupdate.cut_off_watch(config),
                                            my_id):
            print(f"Single-instance check: I am {mine} and stayed up after a "
                  f"self-update whose watch a restart cut off — it is "
                  f"settled, a later {mine}_old takes nothing back.")
            selfupdate.close_cut_off_watch(config)
        elif up is False:
            print(f"Single-instance check: I am {mine}, after a self-update "
                  f"whose watch a restart cut off, and did not stay up "
                  f"({why}) — the proof stays for {mine}_old.")
    except Exception as e:                                  # noqa: BLE001
        print(f"Single-instance check: watching myself after a cut-off "
              f"self-update failed (non-fatal): {e}")


def _exit_on_term():
    """Have SIGTERM end me with code 0 while I watch `<n>`; the handler
    before, for `_restore_term`. PID 1 ignores a signal it has no
    handler for. None where it cannot be set."""
    try:
        before = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
        return before
    except (ValueError, OSError, TypeError):
        return None


def _restore_term(before):
    if before is None:
        return
    try:
        signal.signal(signal.SIGTERM, before)
    except (ValueError, OSError, TypeError):
        pass


def _restart_off(run, name):
    try:
        r = run(["update", "--restart=no", name], timeout=20)
    except Exception as e:                                  # noqa: BLE001
        print(f"Single-instance check: no answer to the restart policy of "
              f"{name} ({e})")
        return False
    if getattr(r, "returncode", 1) != 0:
        print(f"Single-instance check: the daemon would not set the restart "
              f"policy of {name} to no: "
              f"{(getattr(r, 'stderr', '') or '').strip()[:200]}")
        return False
    return True


def _step_down(config, run, mine, base, clock):
    print(f"Single-instance check: I am {mine}, and {base} runs on the same "
          f"data — an interrupted self-update brought us both up. Stepping "
          f"down, {base} stays.")
    off = _restart_off(run, mine)
    try:
        _write_note(config, base, mine, off, clock)
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not leave a note for {base} (non-fatal): {e}")
    if not off:
        # An exit alone comes straight back under `always` or
        # `unless-stopped`. A stop by the daemon does not, until the next
        # boot. Its SIGTERM reaches PID 1 only with a handler set.
        print(f"Single-instance check: asking the daemon to stop {mine}.")
        try:
            signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
        except (ValueError, OSError):
            pass
        try:
            run(["stop", mine], timeout=60)
        except Exception as e:                              # noqa: BLE001
            print(f"Single-instance check: the stop of {mine} did not "
                  f"answer ({e}); exiting.")
    return {"step_down": True, "restart_off": off, "name": base, "old": mine}


def _take_back(config, run, mine, base, other, why, my_id=None, asked=None):
    """`<n>` did not stay up beside me, `<n>_old`, and the helper log
    proves its watch of this `<n>` was cut off: the helper's rollback,
    done by the start. `<n>` goes (its image stays), I take its name,
    the automatic self-update leaves that image out
    (`selfupdate.remember_refused`), and only this self-update's history
    row is marked rolled back. A remove the daemon does not do leaves
    everything as it is and says so (`take_back_refused`). A rename it refuses or does not
    answer leaves me as `<n>_old`, or not known: `renamed` is False or
    None then, `name` stays `<n>` and `running` is `<n>_old`, and
    `message` says the rename was not confirmed instead of "runs as
    `<n>` again" (review of 1391caf).

    Who asked in private comes with both ends (`reply_to`): `asked`, read
    by `_check` with the proof, before the watch and before anything is
    touched: what the new version's start kept (`selfupdate.watch_reply`),
    or the marker it never read (`selfupdate.marker_reply`). A remove or rename with no answer is
    asked about once more (`_there`): a remove that went through goes on
    as one that answered; one not known is `take_back_refused` with
    `noanswer`. A rename still not known is `renamed` None.

    A stop (SIGTERM) is heard here as in the watch before it: until
    the remove is sent I exit at once, nothing touched. From the remove
    on it waits for the end of the take-back — a stop in between left
    no container called `<n>` — and then I exit (delta audit over
    F13), with `<n>`'s restart policy and the take-back left for my
    next start to say (`_left_for_next_start`, review of 0598f4f). So
    is a remove with no answer where nobody could say whether `<n>` is
    still there; one known to be there runs and says the rest.

    A take-back that went through gives me `<n>`'s restart policy
    (`_take_policy`), with or without a stop in it: `<n>`'s next life
    sets mine to `no` before its stop, and that stop may never come
    (delta audit over F14). So does a remove refused or not answered
    with no stop in it: I run on as `<n>_old` (review of d68d37b). That
    holds until `<n>` starts once more: its start sets mine to `no` and
    stops me (`_stop_old`), so the advice says how to start me and give
    the policy back after the rename (delta audit 6 over F15)."""
    print(f"Single-instance check: I am {mine}, and {base} did not stay up "
          f"({why}) — a self-update whose watch a restart cut off. Going "
          f"back: removing {base}, taking its name.")
    import selfupdate
    term = {"late": False, "came": False, "base": None}

    def on_term(*_):
        if not term["late"]:
            os._exit(0)
        term["came"] = True
    try:
        signal.signal(signal.SIGTERM, on_term)
    except (ValueError, OSError, TypeError):
        pass

    def heard(result):
        if term["came"]:
            now = result.get("running") or mine
            # A remove with no answer where nobody could say whether
            # `<n>` is still there: it may be gone, and I would be the
            # only Docksentry, down and silent (should-fix batch over
            # aef95b2). One known to be there runs; it says the rest.
            if result.get("rolled_back") or (
                    result.get("noanswer") and term["base"] is None):
                _left_for_next_start(config, run, now, other, result,
                                     my_id)
            print(f"Single-instance check: a stop came during the "
                  f"take-back; it is over, so I exit now as {now}.")
            os._exit(0)
        return result
    reply_to = asked
    labels = ((other or {}).get("Config") or {}).get("Labels") or {}
    note = {"version": str(labels.get("org.opencontainers.image.version")
                           or ""),
            "image": str(((other or {}).get("Config") or {}).get("Image")
                         or ""),
            "image_id": str((other or {}).get("Image") or ""),
            "reason": why}
    noanswer = False
    term["late"] = True
    try:
        r = (types.SimpleNamespace(returncode=0) if why == "gone"
             else run(["rm", "-f", base], timeout=60))
        removed = getattr(r, "returncode", 1) == 0
        if not removed:
            print(f"Single-instance check: the daemon would not remove "
                  f"{base}: {(getattr(r, 'stderr', '') or '').strip()[:200]}"
                  f" — starting normally beside it, nothing else touched.")
    except Exception as e:                                  # noqa: BLE001
        # No answer is not "not done": I ask once more. A remove that
        # went through and was taken for one that did not left me as
        # `<n>_old` beside nothing, and with a stop in it, down without
        # a word (should-fix batch over aef95b2).
        term["base"] = _there(run, base)
        removed, noanswer = term["base"] is False, term["base"] is not False
        if removed:
            print(f"Single-instance check: no answer to the remove of "
                  f"{base} ({e}), but it is gone — going on.")
        else:
            print(f"Single-instance check: no answer to the remove of "
                  f"{base} ({e}) — starting normally beside it.")
    if not removed:
        # Two Docksentry on one data directory, and only stdout said so
        # (delta audit over F12). The proof stays: the next start tries
        # again — `main` leaves the helper log alone after this, which
        # it took when the log was older than the helper's longest watch
        # (delta audit over F13). Neither the exit marker nor the
        # version file is mine.
        if not term["came"]:
            # I run on as `<n>_old`, maybe the only Docksentry, and
            # `<n>`'s start may have left me on `no`: whoever follows the
            # advice (remove `<n>`, rename me) kept the one that runs on
            # `no`, and a reboot left it down (review of d68d37b). A next
            # start of a looping `<n>` sets `no` again and stops me; the
            # advice covers that case. A stop in here is `heard()`'s: one
            # known to have `<n>` beside it keeps the policy `<n>`'s
            # start gave it.
            _take_policy(run, mine, other, my_id)
        return heard({"take_back_refused": True, "name": base, "old": mine,
                      "new": selfupdate._not_alive_name(note),
                      "noanswer": noanswer, "reply_to": reply_to,
                      "old_ran": True, "exit_unknown": True})
    try:
        r = run(["rename", mine, base], timeout=30)
        renamed = getattr(r, "returncode", 1) == 0
        if not renamed:
            print(f"Single-instance check: the daemon would not rename "
                  f"{mine} to {base}: "
                  f"{(getattr(r, 'stderr', '') or '').strip()[:200]} — "
                  f"running on as {mine}.")
    except Exception as e:                                  # noqa: BLE001
        # Asked once more, as for the remove: no container under my old
        # name means the rename went through. Taken for "not known", the
        # start said the rename was not confirmed, and with a stop in it
        # the note went under a name no next start reads (should-fix
        # batch over aef95b2).
        left = _there(run, mine)
        renamed = None if left is None else not left
        if renamed:
            print(f"Single-instance check: no answer to the rename of "
                  f"{mine} ({e}), but it is {base} now.")
        else:
            print(f"Single-instance check: no answer to the rename of "
                  f"{mine} ({e}) — running on as {mine} if it did not "
                  f"happen.")
    skipped = selfupdate.remember_refused(config, note)
    try:
        from version import VERSION
        selfupdate.mark_rolled_back(getattr(config, "history_file", None),
                                    note, container=base, old=VERSION)
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not mark the rolled-back self-update (non-fatal): {e}")
    _take_policy(run, base if renamed else mine, other, my_id)
    selfupdate.close_cut_off_watch(config)
    return heard({"rolled_back": True, "name": base, "old": mine,
                  "renamed": renamed, "running": base if renamed else mine,
                  "new": selfupdate._not_alive_name(note),
                  "skipped": skipped, "why": why, "reply_to": reply_to,
                  # The exit marker on the shared data is the new
                  # version's, and so is the version file: no hard kill
                  # to claim, no update to announce.
                  "exit_unknown": True, "old_ran": True})


def _left_for_next_start(config, run, now, other, result, my_id=None):
    """A stop came during a take-back that went through, or whose
    remove got no answer either way, and I exit before my start says
    it: the result goes into the note for my next start (`take_note`),
    under both names when the rename is not known, and I get the
    restart policy `<n>` had.
    The stop that comes there is mostly `<n>`'s next life stopping me
    (`_stop_old`), which set my policy to `no` first and is gone with
    `<n>` now; Docker 29.5.3 carries a stop through to the kill after
    its timeout when the client that asked is gone (measured
    03.12.2026, `docker stop --time 15` with its CLI killed after 2 s:
    exit 137 at 15 s). Without this the only Docksentry left was down,
    had said nothing, and a reboot left it down (review of 0598f4f).
    The policy goes to my own id (`my_id`, from my inspect at the
    start), not to a name: a rename that went through with no answer,
    and no answer to the inspect after it either, left `now` at
    `<n>_old`, a name that was gone, and I stayed down with `no`
    (follow-up to fecf61d). A take-back that went through gave it
    already (`_take_policy`); here it is for a remove with no answer.
    The policy brings me back at the next daemon start only with
    `always`: with `unless-stopped` a container a `docker stop` stopped
    stays down after a reboot (measured for the delta audit over F13 in
    a throwaway Docker-in-Docker, Docker 29.10.0), and only a `docker
    start` by hand brings it back. Never raises."""
    note = {"name": now, "ts": time.time(), "rolled_back": result}
    start_it = f"`docker start {now}`"
    if result.get("rolled_back") and result.get("renamed") is None:
        # Nobody knows whether I am `<n>` or `<n>_old` now: the next
        # start reads it under either (`take_note`), and the hint names
        # both.
        note["or_name"] = result.get("name")
        start_it = (f"`docker start {result.get('name')}` (or "
                    f"`docker start {now}`, if the rename did not happen)")
    try:
        from container_store import atomic_write_json
        atomic_write_json(note_path(config), note)
        print(f"Single-instance check: the take-back is left for my next "
              f"start to say; {start_it} starts it.")
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not leave the take-back for the next start "
              f"(non-fatal): {e}")
    if not result.get("rolled_back"):
        _take_policy(run, now, other, my_id)


def _take_policy(run, now, other, my_id=None):
    """Give my container (`my_id`, else the name `now`) the restart
    policy `other` (`<n>`) had. Nothing for `no` or none. Never
    raises."""
    pol = (((other or {}).get("HostConfig") or {}).get("RestartPolicy")
           or {})
    name = str(pol.get("Name") or "")
    if not name or name == "no":
        return
    if name == "on-failure" and pol.get("MaximumRetryCount"):
        name += f":{pol['MaximumRetryCount']}"
    target = my_id or now
    try:
        r = run(["update", f"--restart={name}", target], timeout=20)
        if getattr(r, "returncode", 1) != 0:
            print(f"Single-instance check: the daemon would not give {now} "
                  f"the restart policy {name}: "
                  f"{(getattr(r, 'stderr', '') or '').strip()[:200]}")
    except Exception as e:                                  # noqa: BLE001
        print(f"Single-instance check: no answer to the restart policy of "
              f"{now} ({e})")


def _stop_old(config, run, mine, old):
    print(f"Single-instance check: {old} runs beside me on the same data — "
          f"an interrupted self-update brought both up. Stopping it and "
          f"keeping it.")
    off = _restart_off(run, old)
    wait = int(getattr(config, "docker_stop_timeout", 60) or 60)
    had_marker, put_back = _keep_exit_marker(config)
    stopped = False
    try:
        r = run(["stop", "-t", str(wait), old], timeout=wait + 30)
        stopped = getattr(r, "returncode", 1) == 0
        if not stopped:
            print(f"Single-instance check: the daemon would not stop {old}: "
                  f"{(getattr(r, 'stderr', '') or '').strip()[:200]}")
    except Exception as e:                                  # noqa: BLE001
        print(f"Single-instance check: no answer to the stop of {old} ({e})")
    if stopped:
        put_back()
    return {"stopped": stopped, "restart_off": off, "name": mine, "old": old,
            "old_ran": True,
            "exit_unknown": not had_marker}


def message(t, result):
    """The start's sentence for what `check` did, or ""."""
    if result and result.get("rolled_back"):
        from version import VERSION
        # Said at a later start, from the note a stop left
        # (`_left_for_next_start`): not "at this start".
        later = "_before" if result.get("before") else ""
        if result.get("renamed", True):
            text = t("pair_rolled_back" + later, name=result.get("name", ""),
                     new=result.get("new", "?"), old=f"v{VERSION}")
        else:
            text = t("pair_rolled_back_unrenamed" + later,
                     name=result.get("name", ""),
                     running=result.get("running", ""),
                     new=result.get("new", "?"), old=f"v{VERSION}")
        if result.get("skipped"):
            text += " " + t("selfupdate_not_alive_skip")
        # The reason, in the helper's words, as its own rollback shows it
        # (delta audit over F12).
        if result.get("why"):
            import selfupdate
            text += "\n" + t("pair_rolled_back_log", detail=(
                f"{selfupdate.HELPER_NOT_UP_LINE} ({result['why']})"))
        return text
    if result and result.get("take_back_refused"):
        # No answer is not a refusal: the remove may have gone through
        # (delta audit over F13).
        return t("pair_take_back_noanswer" if result.get("noanswer")
                 else "pair_take_back_refused", name=result.get("name", ""),
                 old=result.get("old", ""), new=result.get("new", "?"))
    if not result or result.get("step_down") or "stopped" not in result:
        return ""
    if not result.get("stopped"):
        # Where the policy stayed (Podman 4.9), a renamed copy keeps it
        # and starts at every boot: the rename advice is Docker's only
        # (delta audit over F12).
        key = ("pair_old_running" if result.get("restart_off")
               else "pair_old_running_policy")
    elif result.get("restart_off"):
        key = "pair_old_stopped"
    else:
        key = "pair_old_stopped_policy"
    return t(key, name=result.get("name", ""), old=result.get("old", ""))
