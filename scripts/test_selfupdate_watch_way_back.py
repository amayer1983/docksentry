#!/usr/bin/env python3
"""A reboot inside the self-update watch, measured on real daemons.

The live repeat of the self-update scenarios on Docker 29.10.2, Podman
4.9.4 and Podman 5.8.9 (21.12.2026) found these, each with its
measurement:

- `unless-stopped`, a reboot in the watch, and a new version that dies
  before its own start code runs: no Docksentry at all. The helper gave
  `<n>_old` its owner's `unless-stopped` back right after the new
  container started, and a stopped `unless-stopped` container stays down
  at a daemon start (Docker, Podman 5) or is never started at a boot
  (Podman 4.9). The only hand-back was the new version's own code. Now
  `<n>_old` keeps the `always` it was lent until the watch has a verdict,
  and `<n>` leaves it so until it has stayed up.
- A crash of the new version inside the watch was told as "killed rather
  than stopped … Exit 137" (every measured death was exit 1), beside the
  take-back sentence.
- "Docksentry updated" came at the new version's first start, inside the
  watch, and "rolled back" after it. Now "updated" waits for the verdict.
- Two restarts from outside (`docker restart`) in the watch rolled back
  as decided, but the image that never died was left out of the
  automatic self-update, and the sentence said it did not stay up.
- `<n>_old` started at a boot ignored `<n>`'s SIGTERM for its whole
  30 s watch: Python as PID 1 has no handler until the pair check sets
  one, after the heavy imports.
- A take-back whose `rm -f <n>` answered non-zero although `<n>` was gone
  (Podman 4.9) said "Going back failed".

Plus three from the review of the should-fix batch: the pair thread's
phase after the helper is gone counted from the start of the whole wait,
and the minutes of the not-settled sentence came with a decimal point in
every language.

The helper script runs under `sh` against the stand-in `docker` of
test_selfupdate_alive.py; the start through the real `main.main()` with
the daemon of test_selfupdate_one_instance.py stood in (only their
definitions run here, none of their checks).
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
P = os.path.join(HERE, "test_selfupdate_alive.py")
_src = open(P, encoding="utf-8").read().split(
    "# ── a new version that dies, measured")[0]
ga = {"__name__": "alive_defs", "__file__": P}
exec(compile(_src, P, "exec"), ga)
drive, back, kept = ga["drive"], ga["back"], ga["kept"]
selfupdate = ga["selfupdate"]

OI = os.path.join(HERE, "test_selfupdate_one_instance.py")
_oi = open(OI, encoding="utf-8").read().split(
    "# ── I am ds_old, ds runs: I step down")[0]
go = {"__name__": "oi_defs", "__file__": OI}
exec(compile(_oi, OI, "exec"), go)
start, NEW_ID, OLD_ID, LOG = go["start"], go["NEW_ID"], go["OLD_ID"], go["LOG"]
SOURCE, HELPER_ID, Daemon = go["SOURCE"], go["HELPER_ID"], go["Daemon"]
Bot, CP = go["Bot"], go["CP"]
acted = go["acted"]
single_instance = go["single_instance"]
APP = go["APP"]

from i18n import get_translator  # noqa: E402
import version as _version  # noqa: E402

checks = {}
V = _version.VERSION
EN = get_translator("en")
US = "unless-stopped"
RESTARTED_OUTSIDE = getattr(selfupdate, "RESTARTED_OUTSIDE",
                            "restarted_outside")


def safe(fn):
    try:
        return bool(fn())
    except Exception as e:                                  # noqa: BLE001
        print(f"      → {type(e).__name__}: {e}")
        return False


def idx(o, pred):
    return [i for i, a in enumerate(o.calls) if pred(a)]


def upd(o, pol, ref=OLD_ID):
    return idx(o, lambda a: a[:1] == ["update"]
               and f"--restart={pol}" in a and a[-1] == ref)


def looks(o):
    """The helper's looks at the new container in its watch."""
    return idx(o, lambda a: a[:1] == ["inspect"]
               and "{{.RestartCount}}" in " ".join(a))


def boots(policy, stopped):
    """Whether a daemon start brings a container up: `always` does,
    `unless-stopped` only one that was running (Docker and Podman 5,
    measured 21.12.2026; Podman 4.9 starts no `unless-stopped` at all)."""
    return policy == "always" or (policy == US and not stopped)


# ── the helper: `<n>_old` keeps `always` until the verdict ───────────
o = drive("up", policy=US, own_id=OLD_ID, run_id=NEW_ID)
checks["unless-stopped, a good update: kept, `<n>_old` removed"] = (
    kept(o) and o.rc == 0)
checks["…`<n>_old` keeps the `always` it was lent through the whole "
       "watch: its owner's policy does not come back before the last "
       "look"] = safe(
    lambda: upd(o, "always") and looks(o)
    and all(i > looks(o)[-1] for i in upd(o, US)))
checks["…it comes back once the watch kept the new one, before the "
       "remove of `<n>_old` (a remove that fails leaves no `always`)"] = (
    safe(lambda: upd(o, US) and upd(o, US)[0] < idx(
        o, lambda a: a == ["rm", "ds_old"])[0]))
o = drive("up", policy=US, own_id=OLD_ID, run_id=NEW_ID,
          refuse={"rm_old": "Error response from daemon: cannot remove"})
checks["…a remove of `<n>_old` the daemon refuses leaves it on its "
       "owner's policy, stopped"] = (
    o.policies.get("ds_old") == US and o.stopped.get("ds_old"))
o = drive("crash", policy=US, own_id=OLD_ID, run_id=NEW_ID)
checks["a verdict against the new version: the old one runs under the name "
       "again, on its owner's policy"] = back(o) and o.policies.get("ds") == US
for pol in ("always", "no", "on-failure"):
    o = drive("up", policy=pol, own_id=OLD_ID, run_id=NEW_ID)
    checks[f"restart: {pol}: still no `docker update` at all"] = (
        kept(o) and not idx(o, lambda a: a[:1] == ["update"]))

# Killed ten seconds into the watch (a reboot): what the boot finds.
K = drive("up", policy=US, own_id=OLD_ID, run_id=NEW_ID,
          kill_at=["inspect", 6, "after"])
checks["killed 10 s into the watch: <n> runs, <n>_old stopped"] = (
    K.gens == {"ds": "new", "ds_old": "old"} and not K.stopped["ds"]
    and K.stopped["ds_old"])
checks["…with the `always` it was lent, so a boot brings it up beside a "
       "new version that never gets as far as its own start code"] = safe(
    lambda: K.policies["ds_old"] == "always"
    and boots(K.policies["ds_old"], K.stopped["ds_old"]))


def watch_of(text):
    """The container a helper log's open watch names (`cut_off_watch`)."""
    p = os.path.join(tempfile.mkdtemp(prefix="wwb-"), LOG)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)
    return selfupdate.cut_off_watch(
        types.SimpleNamespace(selfupdate_helper_log=p))


checks["…the watch in the log is open, naming the new container"] = (
    selfupdate.same_container(watch_of(K.log), NEW_ID))


# ── the start after it ───────────────────────────────────────────────
def box(cid, running, policy, data, **extra):
    c = {"Id": cid, "running": running, "policy": policy, "data": data,
         "source": SOURCE, "looping": False, "health": "none",
         "restarts": 0}
    c.update(extra)
    return c


def lay(**names):
    def cs(data):
        return {n: box(v[0], v[1], v[2], data, **(v[3] if len(v) > 3 else {}))
                for n, v in names.items()}
    return cs


def log_text(text):
    def prep(data):
        with open(os.path.join(data, LOG), "w", encoding="utf-8") as f:
            f.write(text)
    return prep


def version_file(v="0.0.1", marker=False):
    def prep(data):
        with open(os.path.join(data, "version_state.json"), "w") as f:
            json.dump({"version": v}, f)
        if marker:
            with open(os.path.join(data, "last_exit.json"), "w") as f:
                json.dump({"reason": "signal", "signal": "SIGTERM",
                           "ts": time.time(), "done": True}, f)
    return prep


def pol_calls(r, name="ds_old", oid=OLD_ID):
    return [(i, a[1]) for i, a in enumerate(r["daemon"].calls)
            if a[:1] == ["update"] and a[-1] in (name, oid)]


def stay_looks(r, name="ds"):
    return [i for i, a in enumerate(r["daemon"].calls)
            if a[:2] == ["inspect", "--format"] and a[-1] == name
            and go["STAY"] in a]


HELPER = (HELPER_ID, True, "no")

# The new version's first start inside a normal watch: the helper runs,
# `<n>_old` is stopped with the `always` it was lent.
r = start("ds", full=True,
          cs=lay(ds=(NEW_ID, True, US), ds_old=(OLD_ID, False, "always"),
                 ds_updater=HELPER),
          prep=[log_text(K.log)])
checks["first start of the new version inside the watch: <n>_old keeps "
       "`always`, nothing puts a policy on it"] = (
    r["error"] is None and not pol_calls(r)
    and r["daemon"].c["ds_old"]["policy"] == "always")

# A reboot in the watch: both come up; the new one runs and stays up.
r = start("ds", full=True,
          cs=lay(ds=(NEW_ID, True, US), ds_old=(OLD_ID, True, "always")),
          prep=[log_text(K.log)])
_p = pol_calls(r)
checks["a reboot in the watch, both up: <n> stops <n>_old at once"] = (
    r["error"] is None and bool(r["daemon"].verbs("stop", "ds_old")))
checks["…and leaves its `always` until it has stayed up, then `no`"] = safe(
    lambda: [p for _, p in _p] == ["--restart=no"]
    and _p[0][0] > stay_looks(r)[-1])
r = start("ds", full=True,
          cs=lay(ds=(NEW_ID, True, US, {"looping": True}),
                 ds_old=(OLD_ID, True, "always")),
          prep=[log_text(K.log)])
checks["…a new version that does not stay up leaves <n>_old on `always`: "
       "the next boot brings it up to take the version back"] = (
    r["error"] is None and bool(r["daemon"].verbs("stop", "ds_old"))
    and not pol_calls(r) and r["daemon"].c["ds_old"]["policy"] == "always")
# Found stopped (a helper killed in the watch without a reboot).
r = start("ds", full=True,
          cs=lay(ds=(NEW_ID, True, US), ds_old=(OLD_ID, False, "always")),
          prep=[log_text(K.log)])
_p = pol_calls(r)
checks["<n>_old found stopped with the watch open: its owner's policy comes "
       "back once <n> has stayed up, not before"] = safe(
    lambda: [p for _, p in _p] == [f"--restart={US}"]
    and _p[0][0] > stay_looks(r)[-1])
r = start("ds", full=True,
          cs=lay(ds=(NEW_ID, True, US, {"looping": True}),
                 ds_old=(OLD_ID, False, "always")),
          prep=[log_text(K.log)])
checks["…and not at all while it does not"] = (
    r["error"] is None and not pol_calls(r))
# Counter-direction: the watch ended (kept), the helper was killed before
# its remove of `<n>_old`: no proof, the policy goes back at once.
_kept_log = K.log + selfupdate.HELPER_KEPT_LINE + "\n"
r = start("ds", full=True,
          cs=lay(ds=(NEW_ID, True, US), ds_old=(OLD_ID, False, "always")),
          prep=[log_text(_kept_log)])
checks["other way: a watch that ended kept leaves no proof, and a stopped "
       "<n>_old gets its owner's policy at once"] = (
    r["error"] is None
    and [a[1] for a in r["daemon"].calls if a[:1] == ["update"]
         and a[-1] in ("ds_old", OLD_ID)] == [f"--restart={US}"])

# The boot itself: `<n>_old` came up (always), `<n>` dies at every start.
r = start("ds_old", full=True,
          cs=lay(ds=(NEW_ID, True, US, {"looping": True}),
                 ds_old=(OLD_ID, True, "always")),
          prep=[log_text(K.log)])
_d = r["daemon"]
checks["…and that <n>_old takes the version back from a <n> that dies at "
       "every start"] = (
    r["error"] is None and "ds" in _d.c and _d.c["ds"]["Id"] == OLD_ID
    and "ds_old" not in _d.c)
checks["…on its owner's policy, not the lent `always`"] = safe(
    lambda: _d.c["ds"]["policy"] == US)


# ── a daemon restart under live-restore, inside the watch ────────────
# With `live-restore` a daemon restart (a package upgrade) leaves the
# helper and `<n>` running, and starts the stopped `<n>_old` on the
# `always` it was lent (measured in a throwaway dind, Docker 29.10.2,
# `dockerd --live-restore`, 21.12.2026: `<n>_old` up beside `<n>` and the
# helper; on `unless-stopped` it stayed exited). `<n>` runs no new pair
# check then, so `<n>_old`'s own start is the only one that sees it. It
# started normally beside `<n>` for as long as the helper watched (up to
# HEALTH_WAIT_MAX).
_LR = dict(ds=(NEW_ID, True, US), ds_old=(OLD_ID, True, "always"),
           ds_updater=HELPER)
r = start("ds_old", cs=lay(**_LR), prep=[log_text(K.log)])
_d = r["daemon"]
checks["live-restore: <n>_old started beside a running <n> while the helper "
       "watches: it has the daemon stop it by its name, nothing else of the "
       "start runs"] = (
    r["error"] is None and r["exit"] == 0 and not r["reached"]
    and bool(_d.verbs("stop", "ds_old")) and not _d.c["ds_old"]["running"])
checks["…its `always` stays, so a reboot later in the watch still brings it "
       "back"] = (
    not _d.verbs("update") and _d.c["ds_old"]["policy"] == "always")
checks["…<n> and the helper untouched, no note for <n>"] = (
    not acted(r, "ds") and _d.c["ds"]["running"]
    and _d.c["ds_updater"]["running"] and r["note"] is None
    and not _d.verbs("rm") and not _d.verbs("rename"))
checks["…with a SIGTERM handler set before that stop"] = (
    _d.term_at_stop not in (None, signal.SIG_DFL, signal.SIG_IGN))
r = start("ds_old", cs=lay(**_LR), prep=[log_text(K.log)], refuse={"stop"})
checks["…a stop the daemon refuses still ends this start: never two on "
       "one data (`always` brings it back to look again)"] = (
    r["error"] is None and r["exit"] == 0 and not r["reached"])


class _RenamedInStop(Daemon):
    """The helper's rollback renamed `ds_old` to `ds` in the moment of
    the stop: the stop by the old name finds nothing."""

    def _run(self, args, *, timeout=None, **kw):
        if args[:1] == ["stop"] and args[-1] == "ds_old" and "ds_old" in self.c:
            self.calls.append(list(args))
            self.c.pop("ds", None)
            self.c["ds"] = self.c.pop("ds_old")
            return CP(1, "", "Error response from daemon: No such container: "
                             "ds_old\n")
        return super()._run(args, timeout=timeout, **kw)


go["Daemon"] = _RenamedInStop
try:
    r = start("ds_old", cs=lay(**_LR), prep=[log_text(K.log)])
finally:
    go["Daemon"] = Daemon
checks["…renamed back by the helper's rollback in the moment of the stop: "
       "it starts on as <n>, not ended"] = (
    r["error"] is None and r["exit"] is None and r["reached"])
r = start("ds_old", cs=lay(ds=(NEW_ID, False, US),
                           ds_old=(OLD_ID, True, "always"),
                           ds_updater=HELPER), prep=[log_text(K.log)])
checks["…other way: a <n> that is not running while the helper watches "
       "(its rollback comes): normal start, nothing touched"] = (
    r["error"] is None and r["reached"] and not r["daemon"].verbs("stop")
    and not r["daemon"].verbs("update"))
r = start("ds_old", cs=lay(ds=(NEW_ID, True, US),
                           ds_old=(OLD_ID, True, "always")),
          prep=[log_text(K.log)])
checks["…other way: no helper (a reboot cut the watch off): <n>_old watches "
       "<n> as before, it does not just stop"] = (
    r["error"] is None and bool(stay_looks(r)))


# ── one sentence: no "killed … Exit 137" for a crash in the watch ────
def hard_kill(r):
    return any(EN("startup_hard_kill") in m for m in r["told"])


_lay = dict(ds=(NEW_ID, True, US, {"restarts": 1}),
            ds_old=(OLD_ID, False, "always"))
r = start("ds", full=True, cs=lay(**_lay, ds_updater=HELPER),
          prep=[log_text(K.log), version_file(V)])
checks["the new version after a death in the watch (count 1, no exit "
       "marker), the helper still watching: no hard-kill sentence at the "
       "start, the helper's verdict covers it"] = (
    r["error"] is None and not hard_kill(r))
r = start("ds", full=True,
          cs=lay(ds=(NEW_ID, True, US, {"restarts": 1, "looping": True}),
                 ds_old=(OLD_ID, False, "always")),
          prep=[log_text(K.log), version_file(V)])
checks["…a watch a reboot cut off, and the new version does not stay up: "
       "none either, the take-back says it"] = (
    r["error"] is None and not hard_kill(r))
# The death the cut-off watch forgives (one rise of the count,
# `stays_up(cut_off=True)`): no verdict and no take-back follow, and the
# start said "started" and "updated" and nothing about it (review of
# 70fa060, the #62 pattern).
r = start("ds", full=True, cs=lay(**_lay),
          prep=[log_text(K.log), version_file(V)])
checks["…a watch a reboot cut off, one death it forgives and the version "
       "kept: the hard-kill sentence is said once the watch kept it"] = (
    r["error"] is None
    and sum(EN("startup_hard_kill") in m for m in r["told"]) == 1)
r = start("ds", full=True,
          cs=lay(ds=(NEW_ID, True, US), ds_old=(OLD_ID, False, "always")),
          prep=[log_text(K.log), version_file(V)])
checks["…other way: a first start in this daemon life (count 0) after a "
       "power cut in the watch still says it"] = (
    r["error"] is None and hard_kill(r))
r = start("ds", full=True,
          cs=lay(ds=(NEW_ID, True, US, {"looping": True}),
                 ds_old=(OLD_ID, False, "always")),
          prep=[log_text(K.log), version_file(V)])
checks["…at the start, not held for the watch: also where the version then "
       "does not stay up"] = r["error"] is None and hard_kill(r)
r = start("ds", full=True, cs=lay(ds=(NEW_ID, True, US, {"restarts": 1})),
          prep=[version_file(V)])
checks["…and a death with no self-update watch open still says it"] = (
    r["error"] is None and hard_kill(r))
_en = json.load(open(os.path.join(APP, "lang", "en.json"), encoding="utf-8"))
_de = json.load(open(os.path.join(APP, "lang", "de.json"), encoding="utf-8"))
checks["en: the hard-kill sentence does not claim a kill or exit 137 it "
       "never read: killed or crashed"] = (
    "crash" in _en.get("startup_hard_kill", "")
    and "killed rather than stopped" not in _en.get("startup_hard_kill", ""))
checks["de: …too"] = "abgestürzt" in _de.get("startup_hard_kill", "")


# ── "updated" waits for the verdict ──────────────────────────────────
def updated(told):
    head = EN("whatsnew_title", old="0.0.1", new=V)
    return any(head in m for m in told)


def state_version(data):
    try:
        with open(os.path.join(data, "version_state.json")) as f:
            return json.load(f).get("version")
    except (OSError, ValueError):
        return None


def first_start_in_watch(end):
    """The new version's first start while the helper watches it; the
    pair thread is held and run after the start, once the helper is gone
    and its log says `end`."""
    held = []
    real = single_instance.SPAWN
    single_instance.SPAWN = held.append
    data = tempfile.mkdtemp(prefix="wwb-")
    try:
        r = start("ds", full=True, dir=data,
                  cs=lay(ds=(NEW_ID, True, US),
                         ds_old=(OLD_ID, False, "always"),
                         ds_updater=HELPER),
                  prep=[log_text(K.log), version_file("0.0.1",
                                                      marker=True)])
        at_start = (list(r["told"]), state_version(data))
        r["daemon"].c.pop("ds_updater", None)
        with open(os.path.join(data, LOG), "a", encoding="utf-8") as f:
            f.write(end + "\n")
        single_instance.SPAWN = lambda fn: fn()
        import io
        import contextlib
        for fn in held:
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    fn()
            except Exception as e:                          # noqa: BLE001
                print(f"      → the held thread: {type(e).__name__}: {e}")
        return r, at_start, (list(Bot.told), state_version(data)), held
    finally:
        single_instance.SPAWN = real
        import shutil
        shutil.rmtree(data, ignore_errors=True)


r, at_start, later, held = first_start_in_watch(selfupdate.HELPER_KEPT_LINE)
checks["the new version's first start inside the watch says no "
       "'Docksentry updated' yet"] = (
    r["error"] is None and not updated(at_start[0]))
checks["…and leaves the version file as it was, so a start after a cut-off "
       "watch still has it to say"] = at_start[1] == "0.0.1"
checks["…the watch keeps the new version: then it says it, once"] = (
    bool(held) and sum(1 for m in later[0]
                       if EN("whatsnew_title", old="0.0.1", new=V) in m) == 1)
checks["…and the version file says the new version"] = later[1] == V
r, at_start, later, held = first_start_in_watch(
    selfupdate.HELPER_NOT_UP_LINE + " (exited) — reverting")
checks["…a watch that ends in a rollback: never 'updated'"] = (
    r["error"] is None and not updated(later[0]) and later[1] == "0.0.1")
r, at_start, later, held = first_start_in_watch("")
_p = pol_calls(r)
checks["…a helper killed in the watch (no verdict, no reboot): the new "
       "version watches itself on the pair thread and, once it has stayed "
       "up, says 'updated'"] = (
    r["error"] is None and not updated(at_start[0]) and updated(later[0])
    and later[1] == V)
checks["…and only then gives the old one its owner's policy back"] = safe(
    lambda: [p for _, p in _p] == [f"--restart={US}"]
    and _p[0][0] > stay_looks(r)[-1])
r = start("ds", full=True, cs=lay(ds=(NEW_ID, True, US)),
          prep=[version_file("0.0.1", marker=True)])
checks["other way: a start with no self-update watch open says it at once"] = (
    r["error"] is None and updated(r["told"]))
# A reboot in the watch brings both up (the lent `always`): <n>_old ran
# beside me. Its start could have rewritten the version file, and that
# kept "updated" unsaid, for a first start that had said it already. My
# first start in the watch says nothing now, so this start says it once
# it has stayed up (live, Docker 29.10.2, 21.12.2026: nothing at all).
r = start("ds", full=True,
          cs=lay(ds=(NEW_ID, True, US), ds_old=(OLD_ID, True, "always")),
          prep=[log_text(K.log), version_file("0.0.1", marker=True)])
checks["a reboot in the watch, both up, the new one stays up: 'Docksentry "
       "updated', once"] = (
    r["error"] is None and sum(1 for m in r["told"] if updated([m])) == 1)
r = start("ds", full=True,
          cs=lay(ds=(NEW_ID, True, US, {"looping": True}),
                 ds_old=(OLD_ID, True, "always")),
          prep=[log_text(K.log), version_file("0.0.1", marker=True)])
checks["…and not while it does not stay up"] = (
    r["error"] is None and not updated(r["told"]))
r = start("ds", full=True,
          cs=lay(ds=(NEW_ID, True, US), ds_old=(OLD_ID, True, "always")),
          prep=[version_file("0.0.1", marker=True)])
checks["…other way: <n>_old up beside me with no watch open still keeps it "
       "unsaid, as before"] = r["error"] is None and not updated(r["told"])


# ── two restarts from outside are no verdict on the image ────────────
e2 = drive("ext2", policy=US, own_id=OLD_ID, run_id=NEW_ID)
checks["two restarts from outside in the watch: rolled back, as decided"] = (
    back(e2))
checks["…with a reason of their own, not 'restarted'"] = (
    (e2.note or {}).get("reason") == RESTARTED_OUTSIDE)
_cfg = types.SimpleNamespace(selfupdate_refused_file=os.path.join(
    tempfile.mkdtemp(prefix="wwb-"), "selfupdate_refused.json"))
checks["…and that image is not left out of the automatic self-update"] = (
    selfupdate.remember_refused(_cfg, e2.note or {}) is False
    and not os.path.exists(_cfg.selfupdate_refused_file))
checks["…a real death in the watch still is"] = selfupdate.remember_refused(
    _cfg, {"image_id": "sha256:" + "ab" * 32, "reason": "restarted"}) is True
_msg = selfupdate.rollback_message(
    EN, {"version": "3.0.1", "reason": RESTARTED_OUTSIDE}, V)
checks["…the sentence says two restarts from outside, not 'did not stay "
       "up after it started'"] = (
    EN("selfupdate_not_alive", new="v3.0.1", old=f"v{V}") not in _msg
    and "outside" in _msg.split("\n")[0])
checks["…and keeps the reason line of the log"] = (
    f"({RESTARTED_OUTSIDE})" in _msg)


# The same reason on the take-back of `<n>_old` after a cut-off watch
# (`stays_up` gives it): the start's sentence said "it did not stay up",
# and its code block "the new container did not stay up
# (restarted_outside)" (review of 70fa060).
_res = {"rolled_back": True, "why": RESTARTED_OUTSIDE, "name": "ds",
        "new": "v3.0.1"}
for _extra, _label in (({}, ""), ({"before": True}, ", at a later start"),
                       ({"renamed": False, "running": "ds_old"},
                        ", the rename not confirmed")):
    _m = single_instance.message(EN, dict(_res, **_extra))
    checks[f"take-back of <n>_old after two restarts from outside{_label}: "
           f"the two-restarts sentence, no 'did not stay up'"] = (
        EN("selfupdate_restarted_outside", new="v3.0.1", old=f"v{V}") in _m
        and "did not stay up" not in _m
        and selfupdate.HELPER_NOT_UP_LINE not in _m)
_m = single_instance.message(EN, dict(_res, renamed=False, running="ds_old"))
checks["…and with the rename not confirmed, it says how to rename it"] = (
    EN("pair_rename_unconfirmed", running="ds_old", name="ds") in _m
    and "`ds_old`" in _m)
_m = single_instance.message(EN, dict(_res, why="restarted"))
checks["…other way: a death is still 'did not stay up', with its log line"] = (
    EN("pair_rolled_back", name="ds", new="v3.0.1", old=f"v{V}") in _m
    and f"{selfupdate.HELPER_NOT_UP_LINE} (restarted)" in _m)
for lang in sorted(f[:-5] for f in os.listdir(os.path.join(APP, "lang"))
                   if f.endswith(".json")):
    dd = json.load(open(os.path.join(APP, "lang", f"{lang}.json"),
                        encoding="utf-8"))
    s_ = dd.get("pair_rename_unconfirmed", "")
    checks[f"{lang}: the rename sentence names both names"] = (
        "{running}" in s_ and "{name}" in s_
        and s_ in dd.get("pair_rolled_back_unrenamed", ""))


def stay_rows(*rows, **kw):
    t = [0.0]

    def run(args, timeout=None, **_):
        row = [x for x in rows if x[0] <= t[0]][-1]
        return CP(0, f"running {row[1]} 2026-12-03T09:00:{row[2]:06.3f}Z "
                     f"none\n")
    return selfupdate.stays_up(run, "ds", clock=lambda: t[0],
                               sleep=lambda s: t.__setitem__(0, t[0] + s),
                               **kw)


for _cut in (False, True):
    _up, _why = stay_rows((0, 0, 0), (9, 0, 9), (21, 0, 21), cut_off=_cut)
    checks[f"stays_up{' with the proof' if _cut else ''}: a second restart "
           f"from outside has the same reason of its own"] = (
        _up is False and _why == RESTARTED_OUTSIDE)
_up, _why = stay_rows((0, 0, 0), (9, 1, 9))
checks["…a death is still 'restarted'"] = _up is False and _why == "restarted"
for lang in sorted(f[:-5] for f in os.listdir(os.path.join(APP, "lang"))
                   if f.endswith(".json")):
    dd = json.load(open(os.path.join(APP, "lang", f"{lang}.json"),
                        encoding="utf-8"))
    s = dd.get("selfupdate_restarted_outside", "")
    checks[f"{lang}: the two-outside-restarts sentence names both "
           f"versions"] = "{new}" in s and "{old}" in s


# ── <n>_old started at a boot hears <n>'s stop at once ───────────────
def early_term():
    """main.py as PID 1 would run it, blocked in its first daemon
    question (a `docker` that does not answer); a SIGTERM then. The
    return code: 0 = a handler ended it, -15 = no handler (as PID 1 the
    signal would have been ignored)."""
    tmp = tempfile.mkdtemp(prefix="wwb-term-")
    fbin = os.path.join(tmp, "bin")
    data = os.path.join(tmp, "data")
    os.makedirs(fbin)
    os.makedirs(data)
    called = os.path.join(tmp, "called")
    with open(os.path.join(fbin, "docker"), "w") as f:
        f.write(f"#!/bin/sh\ntouch {called}\nexec sleep 20\n")
    os.chmod(os.path.join(fbin, "docker"), 0o755)
    env = dict(os.environ, PATH=fbin + os.pathsep + os.environ["PATH"],
               DATA_DIR=data, WEB_UI="true", BOT_TOKEN="", CHAT_ID="",
               DOCKER_CONFIG=os.path.join(data, ".docker-cfg"),
               PYTHONDONTWRITEBYTECODE="1")
    p = subprocess.Popen([sys.executable, os.path.join(APP, "main.py")],
                         env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, start_new_session=True)
    try:
        t0 = time.monotonic()
        while not os.path.exists(called) and time.monotonic() - t0 < 30:
            if p.poll() is not None:
                break
            time.sleep(0.1)
        reached = os.path.exists(called)
        p.send_signal(signal.SIGTERM)
        try:
            rc = p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            rc = None
        return reached, rc
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        p.wait()
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


_reached, _rc = early_term()
checks["a SIGTERM while the start waits for its first daemon answer ends "
       "it with code 0 (a handler is there from the first line)"] = (
    _reached and _rc == 0)


# ── a remove that answered "failed" and went through ─────────────────
r = start("ds_old", full=True,
          cs=lay(ds=(NEW_ID, True, US, {"looping": True}),
                 ds_old=(OLD_ID, True, "always")),
          prep=[log_text(K.log)], refuse={"lied:rm"})
_d = r["daemon"]
checks["take-back: `rm -f <n>` answers non-zero but <n> is gone: asked "
       "again, and the take-back goes on (rename, no 'going back failed')"] = (
    r["error"] is None and "ds" in _d.c and _d.c["ds"]["Id"] == OLD_ID
    and "ds_old" not in _d.c
    and not any(EN("pair_take_back_refused", name="ds", old="ds_old",
                   new="v9.9.9")[:60] in m for m in r["told"]))
r = start("ds_old", full=True,
          cs=lay(ds=(NEW_ID, True, US, {"looping": True}),
                 ds_old=(OLD_ID, True, "always")),
          prep=[log_text(K.log)], refuse={"rm"})
checks["…other way: a remove refused with <n> still there is refused, as "
       "before"] = (
    r["error"] is None and "ds" in r["daemon"].c
    and r["daemon"].c["ds"]["Id"] == NEW_ID and "ds_old" in r["daemon"].c)


# ── the pair thread: the phase after the helper is gone ──────────────
def watch_on_after_long_helper(helper_looks):
    """`_watch_on` of `ds`: the helper runs for `helper_looks` looks
    (5 s each), then is gone; the first question about `ds_old` after
    that gets no answer, the next ones do. `ds_old` runs beside me."""
    data = tempfile.mkdtemp(prefix="wwb-")
    d = Daemon({"ds": box(NEW_ID, True, US, data),
                "ds_old": box(OLD_ID, True, "always", data),
                "ds_updater": {"Id": HELPER_ID, "running": True,
                               "policy": "no", "data": data}},
               helper_gone_after=helper_looks, dark_first={"ds_old": 1})
    t = [0.0]
    real = (single_instance.CLOCK, single_instance.SLEEP)
    single_instance.CLOCK = lambda: t[0]
    single_instance.SLEEP = lambda s: t.__setitem__(0, t[0] + s)
    cfg = types.SimpleNamespace(
        data_dir=data, docker_stop_timeout=10,
        last_exit_file=os.path.join(data, "last_exit.json"),
        selfupdate_helper_log=os.path.join(data, LOG),
        history_file=os.path.join(data, "update_history.json"))
    me = Daemon._ins("ds", d.c["ds"])
    import io
    import contextlib
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            single_instance._watch_on(
                cfg, d.run, me, "ds", lambda other: True,
                lambda base: selfupdate.helper_watching(cfg, base, run=d.run),
                time.time)
    finally:
        single_instance.CLOCK, single_instance.SLEEP = real
        import shutil
        shutil.rmtree(data, ignore_errors=True)
    return d, buf.getvalue(), t[0]


_d, _out, _t = watch_on_after_long_helper(230)
checks["pair thread: a helper that ran 1150 s, then one question without an "
       "answer: it asks again instead of giving up at once"] = (
    "gave up looking at my pair" not in _out
    and bool(_d.verbs("stop", "ds_old")))
_d, _out, _t = watch_on_after_long_helper(2)
checks["…the same right after a short helper"] = bool(
    _d.verbs("stop", "ds_old"))


# ── the not-settled sentence: no decimal point ───────────────────────
def unsettled(seconds, lang):
    said = []
    ctx = types.SimpleNamespace(
        t=get_translator(lang), _swap_in_flight=True,
        tell=lambda text, skip=(): said.append(text),
        send_message=lambda *a, **k: None)
    real = selfupdate._being_stopped
    selfupdate._being_stopped = lambda: False
    try:
        selfupdate._not_settled(ctx, seconds)
    finally:
        selfupdate._being_stopped = real
    return said[0] if said else ""


checks["not settled after 30 s: '30 seconds', no '0.5'"] = (
    "30 seconds" in unsettled(30, "en") and "0.5" not in unsettled(30, "en"))
checks["…de: '35 Sekunden', no '0.6 Minuten'"] = (
    "35 Sekunden" in unsettled(35, "de")
    and "0.6" not in unsettled(35, "de"))
checks["…after the cap: '300 seconds'"] = "300 seconds" in unsettled(300, "en")
for lang in sorted(f[:-5] for f in os.listdir(os.path.join(APP, "lang"))
                   if f.endswith(".json")):
    dd = json.load(open(os.path.join(APP, "lang", f"{lang}.json"),
                        encoding="utf-8"))
    s = dd.get("selfupdate_helper_unsettled", "")
    checks[f"{lang}: the not-settled sentence counts seconds"] = (
        "{seconds}" in s and "{minutes}" not in s)

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
