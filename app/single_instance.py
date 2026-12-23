#!/usr/bin/env python3
"""Never two Docksentry on the same data (F11).

The self-update stops `<own>`, renames it to `<own>_old`, starts the new
version as `<own>` and has a `--rm` helper watch it before `<own>_old`
goes (F8). A host reboot or a Docker restart inside that watch kills the
helper. With `restart: always` (or Podman's boot unit for it) both
containers come back up, on the same data directory: both poll Telegram,
both schedule updates. (Both, where they can run at once: the two have
the same published ports, and with one the daemon starts only one of
them, which one is chance; measured on Docker 29.10.2, 23.12.2026.) Not with Docker's `unless-stopped`: the helper's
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
  does not is not up. One the daemon itself could not start (its
  `State.Error`, RestartCount 0: I hold the published port it needs) is
  taken back too, so one Docksentry runs under its name, but that is
  no verdict: its image is not left out, and the sentence shows the
  daemon's words (`_start_error`). Without the proof nothing is touched
  and I start beside it, one log line (delta audit over F12: a `<n>_old`
  Podman kept came up at a later boot and took back a good `<n>`).
- I am `<n>` and `<n>_old` runs: it is stopped at once, never removed —
  it is the only copy of the version before. Its restart policy and the
  proof stay as they are until I have stayed up (`_settle_when_up`);
  then its policy goes to `no` and the proof goes. The start message
  says so. When the stop and the proof went at once, a `<n>` that died
  20 s later looped with no way back (measured on Docker, `always`).
- I am `<n>`, nothing watches, and the helper log still proves a cut-off
  watch of me: I watch myself the same way, and where the helper's log
  says the old one was healthy before the stop, with a healthcheck also
  until its first verdict (up to `selfupdate.HEALTH_WAIT_MAX`), as the
  helper would. When I stay up the proof
  goes. Until then the start leaves the log alone; a `<n>_old` started
  later can still go back.
- I am `<n>`, the proof of a cut-off watch of me is open, no helper runs
  (the daemon says so), I have died twice in this life (RestartCount 2
  or more; a daemon start sets it to 0; a `/restart` raises it too and
  is taken off, `_asked_deaths`) and `<n>_old` is there on my
  data: I hand back (`_hand_back`). `<n>_old` is started if it does not
  run, seen running twice over about 3 s, then my own policy goes to
  `no` and I exit 0. `<n>_old` finds a `<n>` that is not up, with proof,
  and takes the version back on the path every version has. With
  `unless-stopped` only `<n>` came up after a reboot and looped. If
  `<n>_old` cannot be started or does not stay running, I go on, my
  policy as it was: no Docksentry at all is worse than one that loops.
  A start by hand sets the count to 0, which is the way out of the rule.
- A helper still watching (`selfupdate.helper_watching`) is the normal
  window: nothing happens now, but one thread asks every
  `selfupdate.WATCH_POLL` s whether the helper still runs (`_watch_on`),
  at most 2 x HEALTH_WAIT_MAX. Gone without a verdict, I do what this
  start would have done. A helper that died while I ran on left the
  proof for ever, and a `<n>_old` started by hand weeks later took back
  a good version (measured on Docker and Podman).
- I am `<n>_old`, `<n>` runs, and the daemon says the helper still runs
  (its log has no verdict): the daemon started me beside a `<n>` that is
  still watched, as a daemon restart under `live-restore` does on the
  `always` I was lent. I have the daemon stop me by my name, my policy
  and everything else untouched (`_stand_aside`); the helper decides.
  Only on the daemon's word: with no answer about the helper I ask again
  (`_helper_runs`), and if none comes nothing is touched and I start
  beside `<n>`. The log alone says "watching" after every reboot in the
  watch, and stopping myself on it left nothing up beside a `<n>` that
  dies at every start. The same word decides for a `<n>` that is not
  running: the helper runs, its rollback comes and I do nothing; no
  helper, I watch `<n>` as after any cut-off watch; no answer, nothing
  is touched.
- A daemon that does not answer one of the questions: nothing happens
  now, one log line. On the `<n>` side the same thread looks again,
  until HEALTH_WAIT_MAX + 120 s. Where the question without an answer
  was the first one, which container I am, the thread asks that again
  first (`_ask_who_again`); as `<n>_old` it then does nothing, and for
  a pair where `<n>` is a version from before this, both run on until
  one is restarted. No stepping down on a suspicion. A daemon that
  answers and has no container that is me is not this: one log line,
  and nothing asks again (`_ask_self`).
- While I watch myself (`settling`), every self-update door says a
  self-update is still checking this version: the next helper begins
  by removing `<n>_old`, the only way back.
- A helper that died half-way (C7). Its first line names the old
  container and the restart policy its owner gave it, and it lends
  `always` to an `unless-stopped` install from before its stop until its
  watch has a verdict. I am `<n>_old`, there is no `<n>`, no helper runs,
  and the line (or the open history row) names my id: I take my name
  back (`_half_swap_back`). I am `<n>` and that old container: my policy
  goes back, and with the helper gone without a word on how it ended the
  swap was cut off (`_cut_short`); not where its log shows that it had
  made the new container: then somebody took me back by hand, and
  nothing is said as a swap that was cut off. I stopped `<n>_old` or found it
  stopped: its policy goes back (`_old_policy_back`), but while the
  watch of me is open only once I have stayed up: a boot in the watch
  brings it up beside me on that `always`, and it takes back a version
  that dies before its own start code runs (with `unless-stopped`
  nothing came up at all, measured 21.12.2026). A `<n>` that was
  created and never started is taken back without refusing its image
  (`selfupdate.NOT_STARTED`).
- A take-back (`_take_back`) leaves a note before its remove
  (`PENDING_NAME`: the ids of `<n>` and of me, the reason, who asked,
  `<n>`'s policy) and takes it away when it is done. A start that finds
  it before anything else (`_finish_pending`): not my id in it, or `<n>`
  is still there, nothing happened and it goes; no answer about `<n>`,
  it stays for the next start; `<n>` is gone, the take-back is finished
  once, the rename first where I still run as `<n>_old`. A remove the
  daemon refused leaves `<n>_old` on `unless-stopped`, not `always`,
  where `<n>` is known to be there: stopped by hand it then stays
  stopped, where `always` brings it back at the next daemon start. With
  both running at a reboot either policy brings both up; the gain is only
  for the one that was stopped on purpose (measured for the beta.3 plan:
  a container `docker stop` stopped).

Only the own pair on the local daemon, and only when the other one
keeps its data where I keep mine (the same mount under `DATA_DIR`): a
`<n>_old` on other data is somebody else's business.
"""
import json
import os
import signal
import subprocess
import threading
import time
import types

#: The note a stepped-down `<n>_old` leaves for `<n>`, in the data
#: directory: the only thing it writes there.
NOTE_NAME = "pair_stepped_down.json"

#: What `_take_back` is about to do, left before its remove and taken
#: away when it is done: a start that finds it finishes what a kill left
#: (`_finish_pending`).
PENDING_NAME = "pair_take_back_pending.json"

#: My starts while the proof of a cut-off watch of me is open: which one
#: came after a `/restart` (`_asked_deaths`).
ASKED_NAME = "pair_asked_restarts.json"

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

#: The hand-back (`_hand_back`): how often `<n>_old` is looked at after
#: its start and how far apart, and the pause before the exit where the
#: daemon would not set my own policy to `no` (Podman 4.9), so that the
#: restarts that follow are no busy loop.
HAND_BACK_LOOKS = 2
HAND_BACK_GAP = 1.5
HAND_BACK_PAUSE = 5

#: `<n>_old` beside a running `<n>` with a helper log that says
#: "watching": how often the daemon is asked whether the helper runs
#: before I go on without an answer, and how far apart (`_helper_runs`).
#: One question is `selfupdate.helper_running`'s 10 s at most.
HELPER_ASKS = 3
HELPER_ASK_GAP = 5

#: The one thread of the pair check (`_start_pair_thread`): on while it
#: runs. `_SETTLING` while it, or the start, watches me
#: (`_settle_when_up`).
_PAIR = {"on": False}
_PAIR_LOCK = threading.Lock()
_SETTLING = threading.Event()


#: The verdict on the self-update watch of this start: `done` once it kept
#: me (`_kept`), and what waits for that (`when_kept`). One start per
#: process; `check` begins it anew.
_KEPT = {"done": False, "fns": []}
_KEPT_LOCK = threading.Lock()


def when_kept(fn):
    """Run `fn` once a self-update watch of me has kept me: now when that
    is known already, else on the pair thread when it comes (the helper's
    log ends kept once the helper is gone, or I stayed up after a cut-off
    watch). A watch that rolls me back removes me, and `fn` never runs;
    neither does it where nothing ever says so (a helper that runs longer
    than the pair thread asks). Never raises."""
    with _KEPT_LOCK:
        if not _KEPT["done"]:
            _KEPT["fns"].append(fn)
            return
    _call_kept(fn)


def _kept():
    """The self-update watch of me kept me: what waits for that runs."""
    with _KEPT_LOCK:
        _KEPT["done"] = True
        fns, _KEPT["fns"] = _KEPT["fns"], []
    for fn in fns:
        _call_kept(fn)


def _call_kept(fn):
    try:
        fn()
    except Exception as e:                                  # noqa: BLE001
        print(f"Single-instance check: what waited for the self-update "
              f"to keep me failed (non-fatal): {e}")


def _kept_by_log(config):
    """Whether the helper log's last watch ended with the helper keeping
    the new version (`selfupdate.HELPER_KEPT_LINE` after its watch line).
    No log, or one without a watch, says nothing."""
    import selfupdate
    text = selfupdate.peek_helper_log(
        getattr(config, "selfupdate_helper_log", None))
    at = text.rfind(selfupdate.HELPER_WATCH_LINE)
    return at >= 0 and selfupdate.HELPER_KEPT_LINE in text[at:]


def settling():
    """True while this Docksentry still watches itself after a start
    beside a cut-off self-update, or after it stopped a `<n>_old` it
    found running (`_settle_when_up`), and only so long.
    The next self-update's helper begins with `rm -f <n>_old`, the only
    way back while nothing is proven. Not tied to the open proof itself:
    a version that stays unhealthy never ends it, and no self-update
    would ever run again."""
    return _SETTLING.is_set()


class _NoAnswer(Exception):
    """The daemon did not answer, or answered something I cannot read."""


def note_path(config):
    return os.path.join(getattr(config, "data_dir", "") or ".", NOTE_NAME)


def pending_path(config):
    return os.path.join(getattr(config, "data_dir", "") or ".", PENDING_NAME)


def _drop_pending(config):
    try:
        os.unlink(pending_path(config))
    except FileNotFoundError:
        pass
    except OSError as e:
        print(f"Could not remove the note of the take-back "
              f"(non-fatal): {e}")


def _forget_note(config):
    """A new result of the take-back is there: an older note of a stop
    during one (`_left_for_next_start`) is no longer true, and a start of
    `<n>` would say it a second time."""
    try:
        os.unlink(note_path(config))
    except OSError:
        pass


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
      exits. `aside`: the daemon says a helper still runs for `<n>`, and
      I had the daemon stop me with my policy and no note
      (`_stand_aside`). No answer about the helper is `unknown`, not
      this.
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
    - `{"stopped": bool, "restart_off": bool or None, "name", "old"}`: I
      am `<n>` and found `<n>_old` running (or its note); `stopped` False
      means it still runs. `restart_off` None: its policy is left until I
      have stayed up (`_settle_when_up`). `exit_unknown`: there was no
      exit marker, and with `<n>_old` up on the same data that is no
      proof of a hard kill, unless it shows that `<n>_old` never read it
      (`_never_read_marker`).
      `old_ran`: `<n>_old` was up (not just its note), so its start may
      have rewritten the version file with its own version.
    - `settling`: I am `<n>`, the helper log proves a cut-off watch of
      me and nothing watches; I watch myself (`_settle_when_up`), and
      the caller leaves the helper log alone. Beside `stopped` too.
    - `{"handed_back": True, "name", "old"}`: I am `<n>`, died twice
      after a cut-off watch, and `<n>_old` runs again to take the
      version back (`_hand_back`); the caller exits 0.
    - `{"unknown": True}`: the daemon did not answer, or the check
      failed: nothing known about the pair, so the caller leaves an open
      proof alone too (delta audit over F14). Also where the helper's
      prep line names me and the daemon does not say whether the helper
      runs (C7): its log stays for the next start. With `cut_short`
      where that was found before the failure.
    - `helper_runs` (True), beside the rest: I am `<n>`, the helper's
      prep line names me, and the daemon said the helper runs. The
      caller keeps the helper's log where its own later question about
      the helper gets no answer.
    - `{"half_swap": True, "renamed", "name", "old", "running",
      "reply_to", "said_by_log"}`: I came up as `<n>_old`, `<n>` is not
      there, and the helper that swapped me is gone half-way: I took my
      name back (`_half_swap_back`). `said_by_log`: the helper's log has
      its own words for it, and the caller says those.
    - `cut_short` (with `reply_to`), beside the rest: I am `<n>` and the
      very container the helper was about to swap, and it died before
      the swap (`_cut_short`).
    - `{}`: nothing to do.

    Never raises."""
    with _KEPT_LOCK:
        _KEPT["done"], _KEPT["fns"] = False, []
    try:
        return _check(config, backend, inspect_self, clock)
    except _NoAnswer as e:
        print(f"Single-instance check: the daemon did not answer ({e}) — "
              f"starting normally.")
        # What was done before the question that got no answer (a swap
        # cut off half-way, `_cut_short`) is still said.
        return {"unknown": True, **(getattr(e, "extra", None) or {})}
    except Exception as e:                                  # noqa: BLE001
        print(f"Single-instance check failed ({e}) — starting normally.")
        # The same for any other failure after `_cut_short`.
        return dict(getattr(e, "extra", None) or {}, unknown=True)


def _check(config, backend, inspect_self, clock):
    import container_backend
    if backend is None:
        backend = container_backend.default_backend()
    run = backend.run
    if inspect_self is None:
        from update_checker import UpdateChecker
        inspect_self = UpdateChecker.inspect_self
    me, not_here = _ask_self(inspect_self)
    if not me:
        if not_here:
            # An answer, not a silence: nothing to ask again. The thread
            # below was started here too and asked for 17 minutes at
            # every start of a Docksentry whose endpoint is another
            # machine, or that runs outside a container.
            print(_NOT_HERE_LINE + " — no pair to look at here, starting "
                  "normally.")
            return {"unknown": True}
        # Asked again later, as where the daemon gave no answer about
        # `<n>_old` (below): with this question unanswered nothing looked
        # at the pair again for the life of the process, and `<n>` and
        # `<n>_old` ran on side by side.
        _start_pair_thread(lambda: _ask_who_again(
            config, run, inspect_self, clock))
        raise _NoAnswer("no answer about my own container")
    mine = _name(me)
    if not mine:
        raise _NoAnswer("my own container has no name")
    same_data, watching = _pair_questions(config, run, me)

    # A take-back a kill cut off after its remove: finished first, before
    # anything reads me as `<n>_old` alone (`_finish_pending`).
    finished = _finish_pending(config, run, me, mine)
    if finished:
        return finished

    if mine.endswith("_old") and len(mine) > 4:
        base = mine[:-4]
        other = _inspect(run, base)
        if other is None:
            back = _half_swap_back(config, run, me, mine, base)
            if back:
                return back
        elif _never_started(other) and not selfupdate_proof_of(
                config, other):
            # A `<n>` that was created and never started, with no id in
            # the helper's log: the helper died inside its `docker
            # create`. The same evidence as for a missing `<n>`.
            back = _half_swap_back(config, run, me, mine, base,
                                   created=other)
            if back:
                return back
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
                # Only on the daemon's word that the helper runs
                # (`_helper_runs`): the log alone says "watching" after
                # every reboot in the watch. Stopping myself on it left
                # nothing up beside a `<n>` that dies at every start;
                # and leaving a `<n>` that is not running to a helper
                # that is not there took nothing back, and the start
                # called the swap one that never happened.
                helper = _helper_runs(run, base)
                if helper is None:
                    raise _NoAnswer(f"whether the self-update helper of "
                                    f"{base} runs")
                if helper is True:
                    if not (running or restarting):
                        # Its rollback comes; nothing of mine to do.
                        return {}
                    # The helper still watches `<n>`, and `<n>` runs:
                    # the daemon started me beside it. A daemon restart
                    # under `live-restore` does that, on the `always` I
                    # was lent (measured, Docker 29.10.2, 21.12.2026),
                    # and `<n>` runs no new pair check then.
                    return _stand_aside(run, mine, base)
                # No helper runs: the watch below, as after any reboot
                # that cut it off.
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
                    refused = _start_error(run, base)
                    if refused:
                        # Not a verdict on the version: the daemon could
                        # not start `<n>` (`_start_error`). I take the
                        # name back all the same, one Docksentry under
                        # its name, but its image is not left out, and
                        # the sentence shows the daemon's words.
                        why = f"{selfupdate.START_REFUSED}: {refused}"
                    # The stop stays heard through the take-back: the
                    # handler went back to the default right after the
                    # watch, and a stop from `<n>`'s next life that came
                    # in the take-back was ignored (delta audit over
                    # F13). `_take_back` says how it is heard there.
                    return _take_back(config, run, mine, base, other, why,
                                      me.get("Id"), asked, me=me)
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

    cut = {} if mine.endswith("_old") else _cut_short(config, run, me, mine)
    try:
        result = _as_new(config, run, me, mine, same_data, watching, clock)
    except _NoAnswer as e:
        # Not asked once at the boot and then never again: the same
        # thread looks again later (`_watch_on`). Both ran on, unseen,
        # where the daemon gave no answer at the first look.
        _start_pair_thread(lambda: _watch_on(config, run, me, mine,
                                             same_data, watching, clock))
        e.extra = cut
        raise
    except Exception as e:                                  # noqa: BLE001
        # Not lost with any other failure either: `_cut_short` may have
        # closed the helper log already, and nobody would say it then.
        try:
            setattr(e, "extra", cut)
        except Exception:                                   # noqa: BLE001
            pass
        raise
    if cut:
        result = dict(result)
        result.update(cut)
    return result


def _pair_questions(config, run, me):
    """`(same_data, watching)` for my inspect `me`: whether another
    container keeps its data where I keep mine, and whether a self-update
    helper still watches (`selfupdate.helper_watching`)."""
    data_dir = (getattr(config, "data_dir", "") or "").rstrip("/") or "/"
    home = _data_home(me, data_dir)

    def same_data(other):
        return home is not None and _data_home(other, data_dir) == home

    def watching(base):
        import selfupdate
        return selfupdate.helper_watching(config, base, run=run)
    return same_data, watching


#: The log line for a daemon that answered and has no container that is
#: me (`_ask_self`); the start and the thread that asks again end it in
#: their own words.
_NOT_HERE_LINE = ("Single-instance check: the daemon answered and has no "
                  "container that is me (as where its endpoint is another "
                  "machine, or where I run outside a container)")


def _ask_self(inspect_self):
    """`(me, not_here)`: my own inspect or None, and whether that None
    was an answer: the daemon answered every question and none of its
    containers is me (`UpdateChecker.inspect_self` keeps that for the
    thread that asked). False for no answer, for several that fit, and
    for a stand-in that does not say. Raises what `inspect_self`
    raises."""
    said = None
    try:
        from update_checker import _SELF_SAID as said
        said.not_here = False
    except Exception:                                       # noqa: BLE001
        said = None
    me = inspect_self()
    return me, bool(not me and said is not None
                    and getattr(said, "not_here", False) is True)


def _ask_who_again(config, run, inspect_self, clock):
    """The pair thread of a start that got no answer about its own
    container. Every `selfupdate.WATCH_POLL` s it asks again, at most
    HEALTH_WAIT_MAX + 120 s, on the clock as well as on the number of
    looks. With an answer and the name `<n>`, it goes on as the pair
    thread of any start that could not settle (`_watch_on`). As
    `<n>_old` nothing is done here: stepping down or taking back belongs
    to a start, and `<n>`'s side stops me. An answer that the daemon has
    no container that is me (`_ask_self`) ends it at once: only no
    answer keeps it asking. Never raises."""
    import selfupdate
    sleep = SLEEP or time.sleep
    mono = CLOCK or time.monotonic
    poll = max(int(selfupdate.WATCH_POLL), 1)
    most = (selfupdate.HEALTH_WAIT_MAX + 120) // poll + 1
    began = mono()
    try:
        for _ in range(most):
            sleep(poll)
            me, not_here = _ask_self(inspect_self)
            if me:
                break
            if not_here:
                print(_NOT_HERE_LINE + " — I stop asking which one I am.")
                return
            if mono() - began >= selfupdate.HEALTH_WAIT_MAX + 120:
                me = None
                break
        else:
            me = None
        mine = _name(me) if me else ""
        if not mine:
            print(f"Single-instance check: gave up asking which container "
                  f"I am after {max(mono() - began, 0):.0f} s — my pair "
                  f"was not looked at.")
            return
        if mine.endswith("_old") and len(mine) > 4:
            print(f"Single-instance check: the daemon answers again, I am "
                  f"{mine} — nothing done from here; {mine[:-4]} looks at "
                  f"the pair at its own start.")
            return
        same_data, watching = _pair_questions(config, run, me)
        _watch_on(config, run, me, mine, same_data, watching, clock)
    except Exception as e:                                  # noqa: BLE001
        print(f"Single-instance check: asking again which container I am "
              f"failed (non-fatal): {e}")


def _start_error(run, name):
    """The daemon's own words for why it could not start `name`
    (`State.Error`), where `name` is not running and has not been up in
    this daemon life (RestartCount 0); "" for anything else, and for no
    answer.

    `<n>` and `<n>_old` have the same published ports. At a daemon start
    only one of them gets them, which one is chance (measured, Docker
    29.10.2 in a throwaway daemon, 23.12.2026: six starts, three each);
    the other stays `exited` with "... port is already allocated" in
    `State.Error`, RestartCount 0, and is not tried again. Where I hold
    the ports, a `<n>` that is not up says nothing about its version. Not
    measured on Podman: where the field is empty, nothing changes."""
    try:
        ins = _inspect(run, name)
    except _NoAnswer:
        return ""
    st = (ins or {}).get("State") or {}
    if not ins or st.get("Running") or st.get("Restarting"):
        return ""
    if _restarts(ins) != 0:
        return ""
    return " ".join(str(st.get("Error") or "").split())[:300]


def _prep(config):
    """`(id, policy, log text)` of the helper's prep line
    (`selfupdate.prep_line`) in the helper log as it is now."""
    import selfupdate
    text = selfupdate.peek_helper_log(
        getattr(config, "selfupdate_helper_log", None))
    pid, pol = selfupdate.prep_line(text)
    return pid, pol, text


def _cut_short(config, run, me, mine):
    """I am `<n>`, and the helper's prep line names my own id: I am the
    container a self-update was about to swap (C7). The helper lent me
    `always` before its stop; where its line says my owner gave me
    `unless-stopped`, that goes back now, whatever else the log says (a
    helper that died between the start of the old container and the
    policy, on its way back, left `always` for good). Not while the
    helper is on its way to stop me: it runs, or the daemon does not
    say, and it has written nothing after its line.

    No helper runs and its log has no words of its own for the end (no
    verdict, no failed create, no refused rename, not kept): it died
    before the swap. `{"cut_short": True, "reply_to"}`, and its log goes
    (`selfupdate.close_cut_off_watch`), so the next start does not say it
    again. Not where the log names a new container the helper had made
    (`selfupdate.cut_off_watch`): the swap happened and I am back under
    my name, by hand; the history row is settled, then the log goes,
    `{}`. The daemon does not say whether
    the helper runs, and the log has no words of its own: `{"unknown":
    True}`, the log stays for the next start. The daemon says it runs
    and the log has no words of its own: `{"helper_runs": True}`. Else
    `{}`. Never raises."""
    import selfupdate
    try:
        my_id = me.get("Id") or ""
        pid, pol, text = _prep(config)
        if not pid or not selfupdate.same_container(pid, my_id):
            return {}
        helper = selfupdate.helper_running(mine, run)
        if helper is False or selfupdate.after_prep(text):
            selfupdate.policy_back(run, my_id or mine,
                                   selfupdate.restart_policy(me), pol, mine)
        elif selfupdate.restart_policy(me) != pol:
            print(f"Single-instance check: the self-update helper may still "
                  f"be on its way to stop me — my restart policy is left as "
                  f"it is for now.")
        if helper is None and not selfupdate.swap_said(text):
            # The log is the only record of my owner's policy: with no
            # answer about the helper it stays for the next start, which
            # looks again (main keeps it for an unknown pair).
            return {"unknown": True}
        if helper is True and not selfupdate.swap_said(text):
            # The daemon said the helper runs. The start asks once more
            # before it takes the log (`selfupdate.take_helper_log`); a
            # question that gets no answer there must not undo this one
            # (`helper_runs`, read in main).
            return {"helper_runs": True}
        if helper is not False or selfupdate.swap_said(text):
            return {}
        made = selfupdate.cut_off_watch(config)
        if made and not selfupdate.same_container(made, my_id):
            # The helper had made the new container and was watching it:
            # the swap did happen, and I run under my name again with no
            # helper and no verdict. Somebody took me back by hand (the
            # commands in docs/updates.md), or a take-back was cut off
            # after its rename. "Cut off before the new version started"
            # was said here, and the history row read "did not happen".
            print(f"Single-instance check: I am {mine}, the container a "
                  f"self-update swapped out, back under my name; its "
                  f"helper had made the new container ({made[:12]}) and "
                  f"is gone without a verdict — taken back by hand, it "
                  f"seems. Nothing is said as a swap that was cut off, "
                  f"and no image is left out: I cannot tell which one "
                  f"it was.")
            # The row first, the log after it: the log is the only thing
            # that says the new container was made. Closed before the
            # start settled the row, a kill in between left the row open
            # with no log, and the next start said "did not happen".
            # Only a row that carries my id and is still open: with the
            # log gone no other row is marked "did not happen"
            # (`settle_history_row`), and the start settles the rest as
            # before.
            try:
                from version import VERSION
                hist = getattr(config, "history_file", None)
                if selfupdate.open_row_of(hist, my_id) and (
                        selfupdate.settle_history_row(
                            hist, VERSION, mine, my_id, lambda: False,
                            text) == "rolled_back"):
                    print("History: the self-update row carries my own id "
                          "and the helper's log shows the new container "
                          "was made — marked rolled back, not 'did not "
                          "happen'")
            except Exception as e:                          # noqa: BLE001
                # The row could not be settled (a history file that cannot
                # be written). The log is the only thing that says the new
                # container was made, so it stays and the next start
                # settles the row; closed here, that start would find an
                # open row and no log and call the swap "did not happen".
                print(f"History fixup failed (non-fatal): {e}; the "
                      f"helper's log stays for the next start")
                return {}
            selfupdate.close_cut_off_watch(config)
            return {}
        asked = selfupdate.marker_reply(config)
        print(f"Single-instance check: I am {mine}, the container the "
              f"self-update was about to swap, and its helper is gone "
              f"without a word on how it ended — the swap was cut off "
              f"before the new version started.")
        selfupdate.close_cut_off_watch(config)
        return {"cut_short": True, "reply_to": asked, "name": mine}
    except Exception as e:                                  # noqa: BLE001
        print(f"Single-instance check: looking at a cut-off self-update "
              f"failed (non-fatal): {e}")
        return {}


def selfupdate_proof_of(config, other):
    """Whether the helper log proves a cut-off watch of `other` (its id
    is the one the log names)."""
    import selfupdate
    return selfupdate.same_container(selfupdate.cut_off_watch(config),
                                     (other or {}).get("Id"))


def _never_started(ins):
    """True for a container that was created and never started (what
    `docker create` leaves): `created`, and Docker's zero time (Podman
    writes it with spaces) as its StartedAt."""
    st = (ins or {}).get("State") or {}
    return (str(st.get("Status") or "") in ("created", "configured")
            and not st.get("Running") and not st.get("Restarting")
            and str(st.get("StartedAt") or "").startswith("0001-01-01"))


def _half_swap_back(config, run, me, mine, base, created=None):
    """I came up as `<n>_old` and the daemon says there is no `<n>`: the
    helper renamed me and died before the new container was there (a
    reboot or daemon restart; `<n>_old` had the `always` the helper lent
    it). Only with evidence that I am that very container: the helper's
    prep line names my own id, or the newest self-update row with my id
    is still open (`selfupdate.open_row_of`); and only where the daemon
    says no helper runs. Somebody may call a container `<n>_old`;
    without that evidence nothing is touched (None). With the evidence
    and no answer about the helper: nothing touched either, but
    `{"unknown": True}`, so the log and the row stay for the next start.

    `created`: the inspect of a `<n>` that exists but was created and
    never started (`_never_started`): the helper was killed inside its
    `docker create`, after the daemon made the container and before the
    id reached the log (no proof, which needs that id). It is removed
    (without `-f`: the daemon refuses anything that runs) so the name is
    free; a refusal or no answer touches nothing else.

    Then I take my name back (by my id), and where the prep line says my
    owner gave me `unless-stopped`, that goes back too (also when the
    rename is refused: I may be the only Docksentry). The helper's log
    goes, unless it has its own words for the end (`said_by_log`: a
    create that failed, a verdict), which the start says instead.
    The history row is the caller's (`settle_history_row(undone=True)`).
    Never raises but `_NoAnswer` from nothing here."""
    import selfupdate
    try:
        my_id = me.get("Id") or ""
        pid, pol, text = _prep(config)
        by_line = bool(pid) and selfupdate.same_container(pid, my_id) and (
            selfupdate.HELPER_KEPT_LINE not in text[text.rfind(
                selfupdate.HELPER_PREP_LINE):])
        by_row = selfupdate.open_row_of(getattr(config, "history_file", None),
                                        my_id)
        if not (by_line or by_row):
            return None
        helper = selfupdate.helper_running(base, run)
        if helper in (True, None):
            print(f"Single-instance check: I am {mine}, there is no {base}, "
                  f"but " + ("the self-update helper still runs" if helper
                             else "the daemon did not say whether the "
                                  "self-update helper runs")
                  + " — nothing touched.")
            # No answer is no verdict: the log and the row stay for the
            # next start (main keeps both for an unknown pair).
            return None if helper else {"unknown": True}
        asked = selfupdate.marker_reply(config)
        said = by_line and selfupdate.swap_said(text)
        if created is not None:
            # At a boot a daemon may still start it (Podman, seconds
            # later): it gets `COME_UP_SECONDS` to show it is no
            # never-started one, in looks as well as seconds.
            sleep = SLEEP or time.sleep
            mono = CLOCK or time.monotonic
            began = mono()
            looks = 0
            while (looks < selfupdate.COME_UP_SECONDS // 2 + 1
                   and mono() - began < selfupdate.COME_UP_SECONDS):
                sleep(2)
                looks += 1
                again = _inspect(run, base)
                if not _never_started(again):
                    print(f"Single-instance check: {base} is not a "
                          f"never-started container any more — nothing "
                          f"touched.")
                    return None
            gone = False
            try:
                r = run(["rm", created.get("Id") or base], timeout=30)
                gone = getattr(r, "returncode", 1) == 0
                if not gone:
                    print(f"Single-instance check: the daemon would not "
                          f"remove the never-started {base}: "
                          f"{(getattr(r, 'stderr', '') or '').strip()[:200]}"
                          f" — nothing touched.")
            except Exception as e:                          # noqa: BLE001
                print(f"Single-instance check: no answer to the removal of "
                      f"the never-started {base} ({e}) — nothing touched.")
                return {"unknown": True}
            if not gone:
                return None
            print(f"Single-instance check: {base} was created and never "
                  f"started, the helper's prep line names me — removed, I "
                  f"take my name back.")
        try:
            r = run(["rename", my_id or mine, base], timeout=30)
            renamed = getattr(r, "returncode", 1) == 0
            if not renamed:
                print(f"Single-instance check: the daemon would not rename "
                      f"{mine} to {base}: "
                      f"{(getattr(r, 'stderr', '') or '').strip()[:200]}")
        except Exception as e:                              # noqa: BLE001
            still = _there(run, mine)
            renamed = None if still is None else not still
            print(f"Single-instance check: no answer to the rename of {mine} "
                  f"({e})" + (f", but it is {base} now." if renamed else "."))
        now = base if renamed else mine
        if by_line:
            selfupdate.policy_back(run, my_id or now,
                                   selfupdate.restart_policy(me), pol, now)
        print(f"Single-instance check: I am {mine}, there is no {base} and "
              f"no helper — a self-update was cut off before the new "
              f"version started. "
              + (f"I run as {base} again." if renamed else
                 f"The rename back to {base} did not go through."))
        if not said:
            selfupdate.close_cut_off_watch(config)
        return {"half_swap": True, "renamed": renamed, "name": base,
                "old": mine, "running": now, "reply_to": asked,
                "said_by_log": bool(said)}
    except Exception as e:                                  # noqa: BLE001
        print(f"Single-instance check: taking my name back after a cut-off "
              f"self-update failed (non-fatal): {e}")
        return None


def _old_policy_back(config, run, other):
    """`<n>_old` (`other`), stopped by me or found stopped: where the
    helper's prep line names it, the `always` the helper lent it goes back
    to its owner's `unless-stopped` (C7). Called where no watch of me is
    open (the helper kept me and died before its remove of `<n>_old`),
    and from `_settle_when_up` once I have stayed up after one: while
    the watch is open, that `always` is the only thing that brings
    `<n>_old` up at a boot to take back a version that dies before its
    own start code runs. Never raises."""
    import selfupdate
    try:
        pid, pol, _ = _prep(config)
        oid = (other or {}).get("Id") or ""
        if pid and selfupdate.same_container(pid, oid):
            selfupdate.policy_back(run, oid, selfupdate.restart_policy(other),
                                   pol, _name(other))
    except Exception as e:                                  # noqa: BLE001
        print(f"Single-instance check: could not put the restart policy of "
              f"my old container back (non-fatal): {e}")


def _as_new(config, run, me, mine, same_data, watching, clock,
            thread=False):
    """The `<n>` side of the check (`check`). `thread`: asked again by
    the pair thread (`_watch_on`) after the start, with nobody to say a
    result to: no note is read, no hand-back, and a watch of myself runs
    on that thread instead of a thread of its own. `_NoAnswer` where
    the daemon does not answer about `<n>_old`."""
    import selfupdate
    old = f"{mine}_old"
    my_id = me.get("Id")
    other = _inspect(run, old)
    note = None if thread else take_note(config, mine, clock)
    # The proof of a cut-off watch of me (`selfupdate.cut_off_watch`).
    proof = selfupdate.same_container(selfupdate.cut_off_watch(config),
                                      my_id)
    asked = _asked_deaths(config, me) if (proof and not thread) else 0
    if (not thread and proof and other and same_data(other)
            and _restarts(me) - asked >= 2):
        handed = _hand_back(config, run, mine, old, other, me,
                            _restarts(me) - asked)
        if handed:
            return handed
        # Not handed back: what `<n>_old` is now, which my start may
        # have changed, decides what comes next.
        other = _inspect(run, old)
    running, restarting = _state(other)
    if other and (running or restarting) and same_data(other):
        if watching(mine):
            if not thread:
                _start_pair_thread(lambda: _watch_on(
                    config, run, me, mine, same_data, watching, clock))
            return {}
        result = _stop_old(config, run, mine, old,
                           first_life=(not thread
                                       and _restarts(other) == 0))
        if result.get("stopped") and not proof:
            # With the watch of me open, the `always` the helper lent it
            # stays until I have stayed up (`_settle_when_up` then sets
            # `no`): it is what brings `<n>_old` up at the next boot to
            # take the version back, should I die before my own start
            # code runs. Given back at once, a reboot with
            # `unless-stopped` left no Docksentry at all (measured on
            # Docker 29.10.2, Podman 4.9.4 and 5.8.9, 21.12.2026).
            _old_policy_back(config, run, other)
        # A note it left as its watch ended under this stop came after I
        # read the notes; this start says the stop (delta audit over F12).
        try:
            os.unlink(note_path(config))
        except OSError:
            pass
        # Its restart policy and the proof stay until I have stayed up:
        # stopped and disarmed at once, `<n>_old` was no way back for a
        # `<n>` that died 20 s later (measured on Docker, `always`).
        if result.get("stopped") or proof:
            if proof:
                result["settling"] = True
            _settle_later(config, run, mine, my_id,
                          old if result.get("stopped") else None, thread)
        return result
    # The proof of a cut-off watch of me, with no helper watching: I see
    # it through myself (`_settle_when_up`). It stayed in /data while
    # nothing ended it, and a `<n>_old` started by hand much later took
    # back a `<n>` that had run fine all along (delta audit over F13).
    # `settling`: the start leaves the helper log alone meanwhile. It took
    # one older than the helper's longest watch, and the proof went with
    # it while `<n>` was still looping.
    # Stopped already, and the helper lent it `always`. With the watch of
    # me open (a helper still watching, or one killed in the watch) that
    # stays until I have stayed up, the way back for a reboot in which I
    # die before my own start code runs; then its owner's policy comes
    # back (`_settle_when_up`, `lent`). Without the watch (a helper killed
    # after it kept me, before its remove of `<n>_old`) at once.
    lent = None
    if other and same_data(other):
        if proof:
            lent = other
        else:
            _old_policy_back(config, run, other)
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
    if proof and not watching(mine):
        result["settling"] = True
        _settle_later(config, run, mine, my_id, None, thread, lent=lent)
    elif proof and not thread:
        # A helper still watches me. It dies in the watch (a kill, OOM)
        # and nobody ever ends the proof: ask on (`_watch_on`).
        _start_pair_thread(lambda: _watch_on(config, run, me, mine,
                                             same_data, watching, clock))
    return result


def _settle_later(config, run, mine, my_id, old, thread, lent=None):
    """Watch myself (`_settle_when_up`): on this thread when it is the
    pair thread already, else on a thread of its own."""
    if thread:
        _SETTLING.set()
        try:
            _settle_when_up(config, run, mine, my_id, old, lent=lent)
        finally:
            _SETTLING.clear()
        return
    _start_pair_thread(lambda: _settle_when_up(config, run, mine, my_id,
                                               old, lent=lent), settle=True)


def _start_pair_thread(fn, settle=False):
    """Run `fn` on the one thread of the pair check; False when one runs
    already (at most one per process) or none could be started. `settle`:
    `settling()` holds from now until `fn` is done."""
    with _PAIR_LOCK:
        if _PAIR["on"]:
            return False
        _PAIR["on"] = True
        if settle:
            _SETTLING.set()

    def body():
        try:
            fn()
        finally:
            with _PAIR_LOCK:
                _PAIR["on"] = False
                _SETTLING.clear()
    try:
        (SPAWN or _spawn)(body)
    except Exception as e:                                  # noqa: BLE001
        with _PAIR_LOCK:
            _PAIR["on"] = False
            _SETTLING.clear()
        print(f"Single-instance check: could not start its thread "
              f"(non-fatal): {e}")
        return False
    return True


def _spawn(fn):
    threading.Thread(target=fn, name="pair-settle", daemon=True).start()


def _settle_when_up(config, run, mine, my_id, old=None, lent=None):
    """I am `<n>`, started with the helper log's proof that its watch of
    me was cut off, and no helper watches, or I stopped `<n>_old`
    (`old`): I watch myself as `<n>_old`
    would (`selfupdate.stays_up`), and by the helper's rule for the
    healthcheck: where the old container was healthy before the stop
    (`h0`, which the helper wrote into its log, `selfupdate.
    cut_off_health`) or still `starting` (there `unhealthy` settles the
    pair, as the helper keeps a new version then), until my check's
    first verdict, up to
    `selfupdate.HEALTH_WAIT_MAX` (`verdict=`). Docksentry's own check
    runs every 60 s, so it was still `starting` at the end of the half
    minute, and a `<n>` that turned unhealthy after it had ended the
    proof (delta audit over F14). Otherwise the half minute, as the
    helper keeps a new version then: a Docksentry whose check never
    passes (SMTP alone gives healthcheck.py nothing to look at) waited
    for the verdict, read `unhealthy` and kept the proof at every start
    (delta audit 6 over F15). A log without `h0` (a helper from before
    F16) gets the half minute too. Up, `old` gets the restart policy
    `no` and the proof goes (`selfupdate.close_cut_off_watch`): a later
    `<n>_old` takes nothing back. `lent`: the inspect of a `<n>_old` I
    found stopped, with the `always` the helper lent it; up, it gets its
    owner's policy back (`_old_policy_back`) before the proof goes. Not
    up, no answer, or I die first: all of it stays, and `<n>_old` can
    still go back, at the next boot too. Up is the verdict that kept me
    (`_kept`). Never raises."""
    import selfupdate
    try:
        h0 = selfupdate.cut_off_health(config)
        wait = (selfupdate.HEALTH_WAIT_MAX
                if h0 in ("healthy", "starting") else 0)
        # Where the old one was still `starting`, `unhealthy` settles the
        # pair (the helper keeps a new version then, too).
        # With the proof, so the one rule `<n>_old` judges by is mine too:
        # a count of 2 is `restarted` here as it is there (two judges
        # that disagreed would close a proof `<n>_old` still takes back).
        up, why = selfupdate.stays_up(run, mine, clock=CLOCK, sleep=SLEEP,
                                      verdict=wait, cut_off=True,
                                      unhealthy_ok=(h0 == "starting"))
        if up:
            if old and _restart_off(run, old):
                print(f"Single-instance check: I am {mine} and stayed up — "
                      f"{old} stays stopped, its restart policy is no now.")
            if lent is not None:
                _old_policy_back(config, run, lent)
        elif old and not selfupdate.same_container(
                selfupdate.cut_off_watch(config), my_id):
            # No proof of a cut-off watch: `<n>_old` takes nothing back
            # whatever I do (its check needs the proof), so the policy it
            # keeps can only bring it up beside me at the next boot, two
            # Docksentry on one data. It goes to no even though I did not
            # stay up (before this it went at once, as it did before C4).
            if _restart_off(run, old):
                print(f"Single-instance check: I am {mine}; nothing proves "
                      f"a cut-off watch, so {old} (stopped) gets its "
                      f"restart policy no although I did not settle.")
        if up and selfupdate.same_container(selfupdate.cut_off_watch(config),
                                            my_id):
            # Said only once the log is really gone: a data directory that
            # is read-only keeps the proof, and "settled" was in the log
            # beside it.
            if selfupdate.close_cut_off_watch(config):
                print(f"Single-instance check: I am {mine} and stayed up "
                      f"after a self-update whose watch a restart cut off "
                      f"— it is settled, a later {mine}_old takes nothing "
                      f"back.")
            else:
                print(f"Single-instance check: I am {mine} and stayed up "
                      f"after a self-update whose watch a restart cut off, "
                      f"but the proof could not be removed (is the data "
                      f"directory read-only?) — it stays, so a later "
                      f"{mine}_old may still take the version back.")
        elif up is False:
            print(f"Single-instance check: I am {mine}, after a self-update "
                  f"whose watch a restart cut off, and did not stay up "
                  f"({why}) — the proof stays for {mine}_old"
                  + (f", and {old} keeps its restart policy." if old
                     else "."))
        elif up is None:
            print(f"Single-instance check: no answer whether I, {mine}, "
                  f"stay up — the proof stays for {mine}_old"
                  + (f", and {old} keeps its restart policy." if old
                     else "."))
        if up:
            _kept()
    except Exception as e:                                  # noqa: BLE001
        print(f"Single-instance check: watching myself after a cut-off "
              f"self-update failed (non-fatal): {e}")


def _watch_on(config, run, me, mine, same_data, watching, clock):
    """The pair thread of a `<n>` whose start could not settle anything:
    a helper still watched, or the daemon did not answer. Every
    `selfupdate.WATCH_POLL` s it asks whether the helper still runs;
    once the daemon says it does not, it does on the `<n>` side what the
    start would have done (`_as_new`), with the same functions. A helper
    that finished normally ended the proof itself: nothing then. While
    the daemon says the helper runs, at most 2 x HEALTH_WAIT_MAX; no
    answer, about the helper or about `<n>_old`, at most
    HEALTH_WAIT_MAX + 120 s; then one log line. Both bounds are on the
    clock as well as on the number of looks: a look is a sleep plus a
    question that may take its 10 s timeout, so counting looks alone let
    a daemon that answers slowly hold this for about three times as long
    as the log said. The dark phase counts from its first dark look and
    starts again after an answer; so does the phase where the helper is
    gone and `<n>_old` gets no answer. Once the daemon says the helper is
    gone and the start's work is done, a log whose watch ended kept is
    the verdict that kept me (`_kept`). Never raises."""
    import selfupdate
    sleep = SLEEP or time.sleep
    mono = CLOCK or time.monotonic
    poll = max(int(selfupdate.WATCH_POLL), 1)
    most_running = 2 * selfupdate.HEALTH_WAIT_MAX // poll + 1
    most_dark = (selfupdate.HEALTH_WAIT_MAX + 120) // poll + 1
    began = mono()
    looks = dark_looks = gone_looks = 0
    dark_since = gone_since = None
    try:
        while True:
            sleep(poll)
            looks += 1
            helper = selfupdate.helper_running(mine, run)
            if helper is None:
                dark_looks += 1
                if dark_since is None:
                    dark_since = mono()
            else:
                dark_looks, dark_since = 0, None
            if helper is False:
                gone_looks += 1
                if gone_since is None:
                    gone_since = mono()
            else:
                gone_looks, gone_since = 0, None
            if helper is False:
                try:
                    _as_new(config, run, me, mine, same_data, watching,
                            clock, thread=True)
                    if _kept_by_log(config):
                        _kept()
                    return
                except _NoAnswer as e:
                    why = str(e)
            else:
                why = "the helper runs" if helper else (
                    "no answer whether the helper runs")
            now = mono()
            if helper is True and (looks < most_running
                                   and now - began
                                   < 2 * selfupdate.HEALTH_WAIT_MAX):
                continue
            if helper is None and (dark_looks < most_dark
                                   and now - dark_since
                                   < selfupdate.HEALTH_WAIT_MAX + 120):
                continue
            if helper is False:
                # `_as_new` had no answer (`_NoAnswer`): the helper is
                # gone, the pair is what stays dark. Its own bound,
                # counted from the first look that found the helper gone:
                # counted from the start of the whole wait, one look
                # without an answer after a helper that had run some
                # 1020 s gave up at once.
                if gone_looks < most_dark and now - gone_since < (
                        selfupdate.HEALTH_WAIT_MAX + 120):
                    continue
            spent = max(now - began, looks * poll)
            if helper is True:
                print(f"Single-instance check: the self-update helper of "
                      f"{mine} still runs after {spent:.0f} s — I stop "
                      f"asking; the proof is left to it.")
            else:
                print(f"Single-instance check: gave up looking at my pair "
                      f"again after {spent:.0f} s ({why}) — nothing "
                      f"touched.")
            return
    except Exception as e:                                  # noqa: BLE001
        print(f"Single-instance check: looking at my pair again failed "
              f"(non-fatal): {e}")


def _restarts(ins):
    """RestartCount of an inspect dict (top level on Docker and Podman);
    0 where it cannot be read. 0 again after every daemon start (measured
    for the beta.3 plan). It counts every exit the restart policy answered,
    `/restart` too (`_asked_deaths`)."""
    try:
        return int((ins or {}).get("RestartCount") or 0)
    except (TypeError, ValueError):
        return 0


def asked_path(config):
    return os.path.join(getattr(config, "data_dir", "") or ".", ASKED_NAME)


def _asked_deaths(config, me):
    """How many of my exits in this daemon life were a restart somebody
    asked for. `/restart` leaves its marker (`selfrestart.record_request`)
    and then ends me with my own SIGTERM; the restart policy brings me
    back and RestartCount goes up as for a death (measured on Docker
    29.5.3 and 29.10.2: a container on `always` or `unless-stopped` that
    SIGTERMs itself and exits 0).
    Every start with an open proof writes down its RestartCount and the
    marker it found there, if that is younger than an hour, as `main`
    reads it, and no earlier start of mine counted it already: a life
    that died before `main` read it leaves it lying. Entries at or above
    my count are from an earlier daemon life and go. 0 where nothing can
    be read: then every exit counts, as before. Never raises."""
    try:
        my_id = me.get("Id") or ""
        count = _restarts(me)
        try:
            with open(asked_path(config), encoding="utf-8") as f:
                kept = json.load(f)
        except (OSError, ValueError):
            kept = {}
        lives = {}
        if isinstance(kept, dict) and kept.get("id") == my_id:
            for k, v in (kept.get("lives") or {}).items():
                try:
                    if int(k) < count:
                        lives[str(int(k))] = v
                except (TypeError, ValueError):
                    pass
        ts = None
        try:
            with open(getattr(config, "restart_request_file", ""),
                      encoding="utf-8") as f:
                ts = float((json.load(f) or {}).get("ts") or 0) or None
        except (OSError, ValueError, TypeError, AttributeError):
            ts = None
        if ts is not None and (time.time() - ts >= 3600
                               or ts in lives.values()):
            ts = None
        lives[str(count)] = ts
        try:
            from container_store import atomic_write_json
            atomic_write_json(asked_path(config),
                              {"id": my_id, "lives": lives})
        except Exception as e:                              # noqa: BLE001
            print(f"Single-instance check: could not write down this "
                  f"start (non-fatal): {e}")
        return sum(1 for k, v in lives.items()
                   if v is not None and 1 <= int(k) <= count)
    except Exception as e:                                  # noqa: BLE001
        print(f"Single-instance check: could not tell asked restarts "
              f"from deaths (non-fatal): {e}")
        return 0


def _hand_back(config, run, mine, old, other, me, count=None):
    """I am `<n>`, the proof of a cut-off watch of me is open and I died
    twice in this life: give `<n>_old` the way back. Only where the
    daemon says no helper runs (no answer is not "no"). `<n>_old` is
    started if it does not run (left alone if it does), looked at
    `HAND_BACK_LOOKS` times `HAND_BACK_GAP` s apart, and only when it
    stays running does my own restart policy go to `no`, last and best
    effort. Its own policy stays: the take-back hands mine on, and that
    is `no` by then. A `<n>_old` on `no` gets mine first, or a reboot
    would bring up neither. The result for the caller to exit 0 on, or
    None to go on as before, my policy as it was: no Docksentry at all
    would be worse than one that loops. `count`: my deaths, the
    restarts somebody asked for taken off. Never raises."""
    import selfupdate
    my_id = me.get("Id")
    if count is None:
        count = _restarts(me)
    try:
        helper = selfupdate.helper_running(mine, run)
        if helper is not False:
            print(f"Single-instance check: I am {mine} and died {count} "
                  f"times after a cut-off self-update, but "
                  + ("its helper still runs" if helper else
                     "the daemon did not say whether its helper runs")
                  + " — not handing back to " + old + ".")
            return None
        sleep = SLEEP or time.sleep
        running, restarting = _state(other)
        if not running and not restarting:
            try:
                r = run(["start", old], timeout=60)
            except Exception as e:                          # noqa: BLE001
                print(f"Single-instance check: the start of {old} got no "
                      f"answer ({e}) — going on as {mine}, my restart "
                      f"policy as it was.")
                return None
            if getattr(r, "returncode", 1) != 0:
                print(f"Single-instance check: the daemon would not start "
                      f"{old}: "
                      f"{(getattr(r, 'stderr', '') or '').strip()[:200]} — "
                      f"going on as {mine}, my restart policy as it was.")
                return None
        for _ in range(HAND_BACK_LOOKS):
            sleep(HAND_BACK_GAP)
            try:
                now = _inspect(run, old)
            except _NoAnswer:
                now = None
            up, again = _state(now)
            if not up or again:
                print(f"Single-instance check: {old} did not stay running — "
                      f"going on as {mine}, my restart policy as it was.")
                return None
        pol = str((((other or {}).get("HostConfig") or {})
                   .get("RestartPolicy") or {}).get("Name") or "")
        if pol in ("", "no"):
            _take_policy(run, old, me, (other or {}).get("Id"))
        print(f"Single-instance check: I am {mine}, a restart cut off the "
              f"self-update's watch of me and I died {count} times since — "
              f"{old} runs again and takes the version back; I exit.")
        if not _restart_off(run, my_id or mine):
            # Podman 4.9: the runtime starts me again, the same rule
            # holds and I exit again; `<n>_old` removes me meanwhile.
            print(f"Single-instance check: waiting {HAND_BACK_PAUSE} s "
                  f"before the exit, so the restarts are no busy loop.")
            sleep(HAND_BACK_PAUSE)
        return {"handed_back": True, "name": mine, "old": old}
    except Exception as e:                                  # noqa: BLE001
        print(f"Single-instance check: handing back to {old} failed "
              f"(non-fatal): {e} — going on as {mine}.")
        return None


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


def _helper_runs(run, base):
    """What the daemon says about the helper `<base>_updater`
    (`selfupdate.helper_running`), asked up to `HELPER_ASKS` times,
    `HELPER_ASK_GAP` s apart, until it answers: True, False, or None
    when it never did. A stop (SIGTERM) ends me with code 0 meanwhile:
    `<n>`'s own start may be stopping me."""
    import selfupdate
    sleep = SLEEP or time.sleep
    before = _exit_on_term()
    try:
        for n in range(HELPER_ASKS):
            if n:
                sleep(HELPER_ASK_GAP)
            said = selfupdate.helper_running(base, run)
            if said is not None:
                return said
        return None
    finally:
        _restore_term(before)


def _stand_aside(run, mine, base):
    """I am `<n>_old`, the daemon says a self-update helper still runs
    for `<n>` and its log has no verdict, and `<n>` runs on my data. I
    have the daemon stop me by my name and leave
    everything else as the helper left it: my policy (a reboot later in
    the watch still brings me back), no note, `<n>` untouched. The
    helper's rollback starts me again under the name, its keep removes
    me once I am stopped. Its remove does not force: a verdict in the
    seconds I am up finds me running and is refused, and I stay behind
    until the next self-update removes me, stopped by this stop or, where
    my check came after the verdict and finds no helper, stepped down. A
    stop by name that finds no `<n>_old` any more is that rollback in the
    same moment: I run on as `<n>` then."""
    print(f"Single-instance check: I am {mine}, a self-update helper still "
          f"watches {base}, and {base} runs on the same data — the daemon "
          f"started me beside it. Asking the daemon to stop me; the helper "
          f"decides.")
    before = _exit_on_term()
    try:
        r = run(["stop", mine], timeout=60)
        if getattr(r, "returncode", 1) != 0:
            print(f"Single-instance check: the daemon did not stop {mine}: "
                  f"{(getattr(r, 'stderr', '') or '').strip()[:200]}")
            if _there(run, mine) is False:
                print(f"Single-instance check: there is no {mine} any more "
                      f"— the helper took the version back; starting "
                      f"normally.")
                _restore_term(before)
                return {}
    except Exception as e:                                  # noqa: BLE001
        print(f"Single-instance check: the stop of {mine} did not answer "
              f"({e}).")
    print(f"Single-instance check: exiting; {base} stays.")
    return {"step_down": True, "aside": True, "name": base, "old": mine}


def _take_back(config, run, mine, base, other, why, my_id=None, asked=None,
               me=None):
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
    # `<n>` known to be there after a remove that did not happen.
    there = False
    # What I am about to do, before the remove: a kill between the remove
    # and the rest leaves no `<n>`, and the next start finishes it
    # (`_finish_pending`). The rows are touched only after the remove is
    # certain, so a remove that does not happen needs nothing undone.
    try:
        from container_store import atomic_write_json
        atomic_write_json(pending_path(config), {
            "my_id": my_id or (me or {}).get("Id") or "",
            "other_id": (other or {}).get("Id") or "",
            "name": base, "old": mine, "ts": time.time(),
            "reply_to": reply_to,
            "policy": ((other or {}).get("HostConfig") or {}).get(
                "RestartPolicy") or {},
            "note": note})
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not leave a note of the take-back before the remove "
              f"(non-fatal): {e}")
    term["late"] = True
    try:
        r = (types.SimpleNamespace(returncode=0) if why == "gone"
             else run(["rm", "-f", base], timeout=60))
        removed = getattr(r, "returncode", 1) == 0
        if not removed and _there(run, base) is False:
            # A non-zero exit is asked about once more, as a remove with
            # no answer is: on Podman 4.9.4 `rm -f` said it failed in its
            # clean-up while the container was gone (live repeat of
            # 21.12.2026), and I said "going back failed" and stayed
            # `<n>_old` beside nothing. No answer to that look is the
            # refusal it said.
            removed = True
            print(f"Single-instance check: the daemon said the remove of "
                  f"{base} failed "
                  f"({(getattr(r, 'stderr', '') or '').strip()[:200]}), "
                  f"but it is gone — going on.")
        there = not removed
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
        there = term["base"] is True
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
        policy_ok = True
        if not term["came"]:
            # I run on as `<n>_old`, maybe the only Docksentry, and
            # `<n>`'s start may have left me on `no`: whoever follows the
            # advice (remove `<n>`, rename me) kept the one that runs on
            # `no`, and a reboot left it down (review of d68d37b). A next
            # start of a looping `<n>` sets `no` again and stops me; the
            # advice covers that case. A stop in here is `heard()`'s: one
            # known to have `<n>` beside it keeps the policy `<n>`'s
            # start gave it.
            # `<n>` is there and runs, and I run too: both under `always`
            # would both come back with a reboot. Mine is `unless-stopped`
            # then; I run, so it brings me back too. Where nobody can say
            # whether `<n>` is there, I may be the only Docksentry, and
            # `<n>`'s own policy stays.
            policy_ok = _take_policy(run, mine, other, my_id,
                                     still_there=there)
        # The result is new: an older note of a stop during a remove is
        # not true any more. A remove nobody could say anything about
        # leaves its note, the next start finishes what it finds.
        _forget_note(config)
        if there or not noanswer:
            _drop_pending(config)
        return heard({"take_back_refused": True, "name": base, "old": mine,
                      "new": selfupdate._not_alive_name(note),
                      "noanswer": noanswer, "reply_to": reply_to,
                      "policy_refused": not policy_ok,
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
    return heard(_after_rename(config, run, mine, base, other, note, why,
                               my_id, me, renamed, reply_to))


def _after_rename(config, run, mine, base, other, note, why, my_id, me,
                  renamed, reply_to):
    """What a take-back does once `<n>` is gone and the rename has been
    tried (`renamed`: True, False or None): the image left out where it
    was a verdict, the history row, the policy, the proof closed. The
    result for the start's sentence. Shared with `_finish_pending`, which
    does it at the start after a kill; every step is the same when done
    twice. A new result removes the notes that said an older one."""
    import selfupdate
    skipped = selfupdate.remember_refused(config, note)
    try:
        from version import VERSION
        if why == selfupdate.NOT_STARTED:
            # `<n>` was created and never started (C7): nothing was
            # tried, the swap did not happen.
            selfupdate.settle_history_row(
                getattr(config, "history_file", None), VERSION, base,
                my_id or "", lambda: False, "", undone=True)
        else:
            selfupdate.mark_rolled_back(getattr(config, "history_file", None),
                                        note, container=base, old=VERSION)
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not mark the rolled-back self-update (non-fatal): {e}")
    _take_policy(run, base if renamed else mine, other, my_id)
    if me is not None and selfupdate.restart_policy(other) in ("", "no"):
        # `<n>` handed back and has `no` now, which `_take_policy` does not
        # hand on: my own policy from the helper's prep line, where the
        # helper lent me `always` (C7).
        pid, pol, _ = _prep(config)
        if pid and selfupdate.same_container(pid, my_id):
            selfupdate.policy_back(run, my_id or (base if renamed else mine),
                                   selfupdate.restart_policy(me), pol,
                                   base if renamed else mine)
    selfupdate.close_cut_off_watch(config)
    _forget_note(config)
    _drop_pending(config)
    return {"rolled_back": True, "name": base, "old": mine,
            "renamed": renamed, "running": base if renamed else mine,
            "new": selfupdate._not_alive_name(note),
            "skipped": skipped, "why": why, "reply_to": reply_to,
            # The exit marker on the shared data is the new
            # version's, and so is the version file: no hard kill
            # to claim, no update to announce.
            "exit_unknown": True, "old_ran": True}


def _finish_pending(config, run, me, mine):
    """The note `_take_back` leaves before its remove (`PENDING_NAME`),
    found at a start. A kill came in the take-back, or it did not
    finish:

    - not my container's id in it: it is not mine, dropped, nothing
      touched;
    - the container `<n>` it names is still there: the remove never
      happened, nothing is done, dropped;
    - no answer about it: left for the next start;
    - gone: the remove happened, and what follows is finished once. I
      am `<n>_old` and no container has `<n>`'s name: the rename first
      (by my id), or I am `<n>` already (killed between the rename and
      the rest). Then the image left out (only for a verdict), the row,
      the policy, the take-back sentence (the result is `rolled_back`,
      so there is no 'updated' message). Where something else holds the
      name `<n>`, nothing is mine to finish: dropped.

    This runs before everything that would read me as `<n>_old` alone
    (C7's `_half_swap_back`: 'did not happen' would be wrong here, the
    remove did happen). None where nothing is finished. `_NoAnswer` is
    caught; never raises."""
    import selfupdate
    path = pending_path(config)
    if not os.path.exists(path):
        return None
    try:
        try:
            with open(path, encoding="utf-8") as f:
                p = json.load(f)
        except (OSError, ValueError):
            p = None
        base = p.get("name") if isinstance(p, dict) else None
        my_id = (me or {}).get("Id") or ""
        other_id = str((p or {}).get("other_id") or "") if base else ""
        if (not isinstance(base, str) or not base or len(other_id) < 12
                or mine not in (base, base + "_old")
                or not isinstance(p.get("note"), dict)
                or not selfupdate.same_container(p.get("my_id"), my_id)):
            print("Single-instance check: a note of a take-back is not "
                  "mine — dropped, nothing touched.")
            _drop_pending(config)
            return None
        try:
            there = _inspect(run, other_id)
        except _NoAnswer as e:
            print(f"Single-instance check: a take-back of mine may have "
                  f"been cut off, and the daemon does not say whether "
                  f"{base} is gone ({e}) — the note stays for the next "
                  f"start.")
            return None
        if there is not None:
            print(f"Single-instance check: a note of a take-back, but "
                  f"{base} is still there — it was never removed, dropped.")
            _drop_pending(config)
            return None
        renamed = True
        if mine != base:
            try:
                held = _inspect(run, base)
            except _NoAnswer as e:
                print(f"Single-instance check: no answer whether {base} "
                      f"exists ({e}) — the note of the take-back stays.")
                return None
            if held is not None:
                print(f"Single-instance check: a note of a take-back, but "
                      f"something else is called {base} now — dropped, "
                      f"nothing touched.")
                _drop_pending(config)
                return None
        print(f"Single-instance check: a take-back of mine was cut off "
              f"after the remove of {base} — finishing it.")
        if mine != base:
            try:
                r = run(["rename", my_id, base], timeout=30)
                renamed = getattr(r, "returncode", 1) == 0
                if not renamed:
                    print(f"Single-instance check: the daemon would not "
                          f"rename {mine} to {base}: "
                          f"{(getattr(r, 'stderr', '') or '').strip()[:200]}"
                          f" — running on as {mine}.")
            except Exception as e:                          # noqa: BLE001
                left = _there(run, mine)
                renamed = None if left is None else not left
                print(f"Single-instance check: no answer to the rename of "
                      f"{mine} ({e})"
                      + (f", but it is {base} now." if renamed else "."))
        pol = p.get("policy")
        other = {"HostConfig": {"RestartPolicy": pol if isinstance(
            pol, dict) else {}}}
        reply = p.get("reply_to")
        reply = reply if isinstance(reply, dict) and reply else None
        return _after_rename(config, run, mine, base, other, p["note"],
                             str(p["note"].get("reason") or ""), my_id, me,
                             renamed, reply)
    except Exception as e:                                  # noqa: BLE001
        print(f"Single-instance check: finishing a cut-off take-back "
              f"failed (non-fatal): {e}")
        return None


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
    written = False
    try:
        from container_store import atomic_write_json
        atomic_write_json(note_path(config), note)
        written = True
        print(f"Single-instance check: the take-back is left for my next "
              f"start to say; {start_it} starts it.")
    except Exception as e:                                  # noqa: BLE001
        print(f"Could not leave the take-back for the next start "
              f"(non-fatal): {e}")
    if not result.get("rolled_back"):
        # The note comes first (a kill may follow at any moment); where
        # the runtime refuses the policy the note is written again with
        # that, so the next start's sentence leaves the advice about a
        # policy out, as the one said at once does (Podman 4.9).
        if not _take_policy(run, now, other, my_id):
            result["policy_refused"] = True
            if written:
                try:
                    atomic_write_json(note_path(config), note)
                except Exception as e:                      # noqa: BLE001
                    print(f"Could not update the note about the refused "
                          f"restart policy (non-fatal): {e}")


def _take_policy(run, now, other, my_id=None, still_there=False):
    """Give my container (`my_id`, else the name `now`) the restart
    policy `other` (`<n>`) had. Nothing for `no` or none. True when it
    went through or there was nothing to do, False when the daemon
    refused or did not answer (the sentence then leaves the advice about
    the policy out). `still_there`: `<n>` is known to be there and runs
    beside me, so an `always` becomes `unless-stopped`: I come back at a
    reboot while I run, as with `always`; the difference is only a stop
    by hand, which `unless-stopped` respects and `always` undoes at the
    next daemon start (not a protection against both coming up at a
    reboot). Never raises."""
    pol = (((other or {}).get("HostConfig") or {}).get("RestartPolicy")
           or {})
    name = str(pol.get("Name") or "")
    if not name or name == "no":
        return True
    if still_there and name == "always":
        name = "unless-stopped"
    if name == "on-failure" and pol.get("MaximumRetryCount"):
        name += f":{pol['MaximumRetryCount']}"
    target = my_id or now
    try:
        r = run(["update", f"--restart={name}", target], timeout=20)
        if getattr(r, "returncode", 1) != 0:
            print(f"Single-instance check: the daemon would not give {now} "
                  f"the restart policy {name}: "
                  f"{(getattr(r, 'stderr', '') or '').strip()[:200]}")
            return False
    except Exception as e:                                  # noqa: BLE001
        print(f"Single-instance check: no answer to the restart policy of "
              f"{now} ({e})")
        return False
    return True


def _never_read_marker(run, old, first_life, wrote):
    """Whether `<n>_old`, which I just stopped, never got as far as
    reading the exit marker on our data: only then is a marker that was
    missing before my stop my own previous run's hard end.

    A start reads the exit marker after it set its shutdown handler
    (`main`, and so in 2.19.3 and both 3.0 betas before this, read in
    their main.py), and that handler writes a marker as its first step.
    So a `<n>_old` that had read mine leaves one of its own when it is
    stopped (`wrote`). One that left none and ended on the stop by
    itself, with exit 0, was still before that handler: in its pair
    check, or earlier. Killed when the stop's timeout ran out (137, or
    anything but 0), it may have got anywhere meanwhile. Not in its
    first life since the daemon started (`first_life`), an earlier one
    may have read it. No answer is not known. All of those: False."""
    if wrote or not first_life:
        return False
    try:
        ins = _inspect(run, old)
    except _NoAnswer:
        return False
    st = (ins or {}).get("State") or {}
    if not ins or st.get("Running") or st.get("Restarting"):
        return False
    code = st.get("ExitCode")
    return isinstance(code, int) and not isinstance(code, bool) and code == 0


def _stop_old(config, run, mine, old, first_life=False):
    """Stop `<n>_old` and keep it. Its restart policy is left to the
    watch of myself (`_settle_when_up`), except where the stop fails:
    then it goes to `no` now, as the start's sentence says.

    `exit_unknown` in the result: there was no exit marker before the
    stop, and `<n>_old` may have read it away (`_keep_exit_marker`).
    Not where it shows that it never did (`_never_read_marker`,
    `first_life`: its RestartCount was 0 when I looked, and I am the
    start, not the pair thread: the thread comes long after my start
    read the marker, and a missing one says nothing there). After a power
    cut in the watch every boot brings `<n>_old` up beside me, and the
    start said nothing about the hard end (measured on Docker 29.10.2
    and Podman 5.8.9, 22.12.2026)."""
    print(f"Single-instance check: {old} runs beside me on the same data — "
          f"an interrupted self-update brought both up. Stopping it and "
          f"keeping it; its restart policy stays until I have stayed up.")
    off = None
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
    exit_unknown = not had_marker
    if stopped:
        # Before the marker goes back to what it was: whether the stop
        # made `<n>_old` write one.
        wrote = os.path.exists(getattr(config, "last_exit_file", "") or "")
        put_back()
        if exit_unknown and _never_read_marker(run, old, first_life, wrote):
            exit_unknown = False
            print(f"Single-instance check: there was no exit marker, and "
                  f"{old} ended on my stop by itself (exit 0) without "
                  f"writing one — it never got to where a start reads "
                  f"mine, so my previous run ended without a clean stop.")
    else:
        off = _restart_off(run, old)
    return {"stopped": stopped, "restart_off": off, "name": mine, "old": old,
            "old_ran": True,
            "exit_unknown": exit_unknown}


def message(t, result):
    """The start's sentence for what `check` did, or ""."""
    if result and (result.get("half_swap") or result.get("cut_short")):
        # A self-update cut off before the new version started (C7). Where
        # the helper's log has its own words for it, the start says those.
        if result.get("said_by_log"):
            return ""
        from version import VERSION
        cut = t("selfupdate_cut_short_start" if result.get("renamed", True)
                else "selfupdate_cut_short_unrenamed", version=VERSION,
                name=result.get("name", ""),
                running=result.get("running", ""))
        rest = message(t, {k: v for k, v in result.items()
                           if k not in ("half_swap", "cut_short")})
        return cut + ("\n" + rest if rest else "")
    if result and result.get("rolled_back"):
        from version import VERSION
        import selfupdate
        if result.get("why") == selfupdate.NOT_STARTED:
            # `<n>` was never started: nothing went back from a version
            # that ran, nothing is refused (C7).
            return t("selfupdate_cut_short_start"
                     if result.get("renamed", True)
                     else "selfupdate_cut_short_unrenamed", version=VERSION,
                     name=result.get("name", ""),
                     running=result.get("running", ""))
        if result.get("why") == selfupdate.RESTARTED_OUTSIDE:
            # Two restarts from outside after a cut-off watch: the version
            # never died, so neither "did not stay up" nor the helper's
            # line for a death (review of 70fa060). The image is not left
            # out (`remember_refused`), and the sentence says so.
            text = t("selfupdate_restarted_outside",
                     new=result.get("new", "?"), old=f"v{VERSION}")
            if not result.get("renamed", True):
                text += " " + t("pair_rename_unconfirmed",
                                name=result.get("name", ""),
                                running=result.get("running", ""))
            return text
        why = str(result.get("why") or "")
        if why.startswith(selfupdate.START_REFUSED + ":"):
            # The daemon could not start `<n>` (`_start_error`): nobody
            # saw the version fail. "It did not stay up" and the helper's
            # line for a death, with my own word for the reason in it,
            # read as a verdict. Its own sentence, the same at a later
            # start, and the daemon's words alone in the block under it.
            text = t("pair_rolled_back_start_refused",
                     new=result.get("new", "?"), old=f"v{VERSION}")
            rename = "" if result.get("renamed", True) else " " + t(
                "pair_rename_unconfirmed", name=result.get("name", ""),
                running=result.get("running", ""))
            said = why[len(selfupdate.START_REFUSED) + 1:].strip()
            block = "\n" + t("pair_rolled_back_log",
                             detail=said) if said else ""
            return text + rename + block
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
        key = ("pair_take_back_noanswer" if result.get("noanswer")
               else "pair_take_back_refused")
        if result.get("policy_refused"):
            # The runtime would not set a restart policy (Podman 4.9): the
            # advice to set one back is no use there.
            key += "_nopolicy"
        return t(key, name=result.get("name", ""),
                 old=result.get("old", ""), new=result.get("new", "?"))
    if not result or result.get("step_down") or "stopped" not in result:
        return ""
    if not result.get("stopped"):
        # Where the policy stayed (Podman 4.9), a renamed copy keeps it
        # and starts at every boot: the rename advice is Docker's only
        # (delta audit over F12).
        key = ("pair_old_running" if result.get("restart_off")
               else "pair_old_running_policy")
    elif result.get("restart_off") is False:
        # Known only from the note of a `<n>_old` that stepped down
        # itself; a stop at this start leaves the policy to the watch of
        # myself (None), and the sentence says what is true now.
        key = "pair_old_stopped_policy"
    elif result.get("restart_off") is True:
        # Known only from the note of a `<n>_old` that stepped down
        # itself: its policy IS `no` already and no settle follows, so the
        # sentence of the settle ("goes to `no` once ... a reboot can
        # bring it back") would be false here.
        key = "pair_old_stopped_off"
    else:
        key = "pair_old_stopped"
    return t(key, name=result.get("name", ""), old=result.get("old", ""))
