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

# The helper's verdict in the seconds `<n>_old` is up there, before its
# own stop: the keep is `docker rm <n>_old` without -f, and the daemon
# refuses that for a running container. Nothing is forced: a `<n>_old`
# that runs may be the only Docksentry in some other crossing, and a
# forced remove would take it.
_X = drive("up", policy=US, own_id=OLD_ID, run_id=NEW_ID, old_up=[20, None])
_after = _X.calls[_X.calls.index(["start", "ds"]):] if (
    ["start", "ds"] in _X.calls) else []
checks["live-restore: the verdict lands while <n>_old is up beside <n>: "
       "the keep's remove is refused, and nothing forces it or stops "
       "<n>_old"] = (
    ["rm", "ds_old"] in _after
    and not any(a[:1] == ["rm"] and "-f" in a for a in _after)
    and not any(a[:1] in (["stop"], ["kill"]) for a in _after)
    and _X.gens == {"ds": "new", "ds_old": "old"}
    and not _X.stopped["ds_old"])
checks["…the new version is kept and runs, the log says kept, no rollback "
       "and no note"] = (
    not _X.stopped["ds"] and selfupdate.HELPER_KEPT_LINE in _X.log
    and "rolling back" not in _X.log and _X.note is None)
checks["…<n>_old is back on its owner's policy, not the lent `always`"] = (
    _X.policies.get("ds_old") == US)
# What is left then: both up, the helper gone, its log ended kept.
# `<n>_old`'s start watches `<n>` and steps down by itself; it stays
# behind stopped until the next self-update removes it.
r = start("ds_old", cs=lay(ds=(NEW_ID, True, US), ds_old=(OLD_ID, True, US)),
          prep=[log_text(_X.log)])
_d = r["daemon"]
checks["…<n>_old's start then finds no helper and a watch that ended kept: "
       "it watches <n> and steps down with its note, <n> untouched"] = (
    r["error"] is None and r["exit"] == 0 and not r["reached"]
    and bool(stay_looks(r)) and r["note"] is not None
    and _d.c["ds"]["running"]
    and not acted(r, "ds") and not _d.verbs("rm") and not _d.verbs("rename"))
checks["…and is left stopped on `no`, there for the next self-update to "
       "remove"] = (
    "ds_old" in _d.c and _d.c["ds_old"]["policy"] == "no")
_X2 = drive("up", policy=US, own_id=OLD_ID, run_id=NEW_ID, old_up=[20, 24])
checks["…other way: <n>_old stood aside before the verdict: the keep "
       "removes it as in any good update"] = kept(_X2) and _X2.rc == 0

# Standing aside ends the only way back for this daemon life, so it needs
# the daemon's word that the helper runs. With no answer about the helper
# the log alone said "still watching" (an open watch line less than
# HEALTH_WAIT_MAX + 120 s old, which is what a reboot in the watch
# leaves), and one helper question that timed out at the boot had
# `<n>_old` stop itself beside a `<n>` that dies at every start: nothing
# ran (driven here on 51109fd: exit 0, one `stop ds_old`, no rename).
_BOOT = dict(ds=(NEW_ID, True, US, {"looping": True, "restarts": 1}),
             ds_old=(OLD_ID, True, "always"))


def helper_asks(r):
    return [a for a in r["daemon"].calls
            if a[:1] == ["inspect"] and a[-1] == "ds_updater"]


r = start("ds_old", cs=lay(**_BOOT), prep=[log_text(K.log)],
          dark_first={"ds_updater": 1})
_d = r["daemon"]
checks["a reboot in the watch, the first question about the helper gets no "
       "answer, <n> dies at every start: <n>_old does not stop itself on "
       "the log's word alone"] = (
    r["error"] is None and not _d.verbs("stop", "ds_old"))
checks["…it asks again, hears that no helper runs, and takes the version "
       "back as without the lost answer"] = (
    r["error"] is None and len(helper_asks(r)) >= 2
    and "ds" in _d.c and _d.c["ds"]["Id"] == OLD_ID and "ds_old" not in _d.c)
r = start("ds_old", cs=lay(ds=(NEW_ID, True, US),
                           ds_old=(OLD_ID, True, "always")),
          prep=[log_text(K.log)], dark_first={"ds_updater": 1})
checks["…the same with a <n> that stays up: watched and stepped down with "
       "its note, not just stopped"] = (
    r["error"] is None and r["exit"] == 0 and bool(stay_looks(r))
    and r["note"] is not None)
r = start("ds_old", cs=lay(**_LR), prep=[log_text(K.log)],
          dark_first={"ds_updater": 1})
_d = r["daemon"]
checks["…other way: the helper runs and only the first question got no "
       "answer: asked again, and it stands aside as before"] = (
    r["error"] is None and r["exit"] == 0 and not r["reached"]
    and bool(_d.verbs("stop", "ds_old")) and not _d.verbs("update")
    and _d.c["ds_old"]["policy"] == "always" and r["note"] is None)
# The look at the log's "watching" is one question about the helper
# already; these lose the one after it as well.
r = start("ds_old", cs=lay(**_BOOT), prep=[log_text(K.log)],
          dark_first={"ds_updater": 2})
_d = r["daemon"]
checks["…two questions without an answer, then one: still asked on, and "
       "the version is taken back"] = (
    r["error"] is None and not _d.verbs("stop", "ds_old")
    and "ds" in _d.c and _d.c["ds"]["Id"] == OLD_ID and "ds_old" not in _d.c)
r = start("ds_old", cs=lay(**_LR), prep=[log_text(K.log)],
          dark_first={"ds_updater": 2})
_d = r["daemon"]
checks["…the same with the helper running: it stands aside once the "
       "daemon says so"] = (
    r["error"] is None and r["exit"] == 0 and not r["reached"]
    and bool(_d.verbs("stop", "ds_old")) and r["note"] is None)
for _what, _cs in (("dies at every start", _BOOT), ("runs", _LR)):
    r = start("ds_old", cs=lay(**_cs), prep=[log_text(K.log)],
              dark_first={"ds_updater": 99})
    _d = r["daemon"]
    checks[f"no answer about the helper at all, <n> {_what}: nothing is "
           f"stopped, removed or renamed, <n>_old starts"] = (
        r["error"] is None and r["exit"] is None and r["reached"]
        and bool(_d.c.get("ds_old", {}).get("running"))
        and not any(_d.verbs(v) for v in ("stop", "rm", "rename", "update")))
    checks[f"…<n> {_what}: the helper's log stays for the start that gets "
           f"an answer"] = LOG in r["data"]
    checks[f"…<n> {_what}: and the question is asked a few times, not for "
           f"ever"] = 2 <= len(helper_asks(r)) <= 6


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


# Said late or not, it is the same sentence with the same count.
def counted(held, *ago):
    def prep(data):
        with open(os.path.join(data, "hard_kill_starts.json"), "w") as f:
            json.dump({"starts": [time.time() - a for a in ago],
                       "held": held}, f)
    return prep


_kept = tempfile.mkdtemp(prefix="hk-watch-")
r = start("ds", full=True, cs=lay(**_lay), dir=_kept,
          prep=[log_text(K.log), version_file(V), counted(False, 600, 60)])
checks["…the third within an hour, held for the watch: 'keeps happening' "
       "once the watch kept it, not the plain one"] = (
    r["error"] is None and not hard_kill(r)
    and sum(EN("startup_hard_kill_again") in m for m in r["told"]) == 1)
with open(os.path.join(_kept, "hard_kill_starts.json")) as f:
    _held = json.load(f).get("held")
checks["…and, said, it is held from then on"] = _held is True
r = start("ds", full=True, cs=lay(**_lay),
          prep=[log_text(K.log), version_file(V), counted(True, 600)])
checks["…and nothing of it where that has been said"] = (
    r["error"] is None and not hard_kill(r)
    and not any(EN("startup_hard_kill_again") in m for m in r["told"])
    and "" not in r["told"])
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


# A power cut in the watch as a boot really leaves it. `<n>_old` keeps
# the `always` it was lent through the whole watch, so every boot in it
# brings `<n>_old` up beside me, and I stop it; the row above (found
# stopped) is not what comes. Live on Docker 29.10.2 (22.12.2026): then
# nobody said the previous run had ended hard. A missing exit marker
# alone proves nothing with `<n>_old` up on my data, its start may have
# read mine away. But it reads it only after its shutdown handler is
# set, and that handler writes a marker as its first step. One that
# ended on my stop by itself (exit 0), in its first life since the
# daemon started, and wrote none never got that far.
def old_wrote_marker(data, name):
    if name == "ds_old":
        stop_marker_at(data)


def stop_marker_at(data):
    with open(os.path.join(data, "last_exit.json"), "w") as f:
        json.dump({"reason": "signal", "signal": "SIGTERM",
                   "ts": time.time(), "done": True}, f)


def signal_line_of(r):
    return any(EN("startup_reason_signal", signal="SIGTERM").strip()[:60]
               in m for m in r["told"])


def power_cut(old=None, log=True, marker=False, **kw):
    return start("ds", full=True,
                 cs=lay(ds=(NEW_ID, True, US),
                        ds_old=(OLD_ID, True, "always", old or {})),
                 prep=([log_text(K.log)] if log else [])
                 + [version_file(V, marker=marker)], **kw)


def old_looks_before_stop(r):
    """How often the daemon was asked about `ds_old` before its stop."""
    calls = r["daemon"].calls
    at = [i for i, a in enumerate(calls) if a[:1] == ["stop"]][0]
    return sum(1 for a in calls[:at]
               if a[:1] == ["inspect"] and "ds_old" in a[1:])


r = power_cut()
_cut = r
checks["a power cut in the watch, both come up, <n>_old ends at once on my "
       "stop and writes no exit marker: the previous run's hard end is "
       "said"] = (
    r["error"] is None and bool(r["daemon"].verbs("stop", "ds_old"))
    and hard_kill(r))
checks["…once, at the start"] = (
    sum(EN("startup_hard_kill") in m for m in r["told"]) == 1)
checks["…beside the sentence about <n>_old, which I stopped"] = any(
    EN("pair_old_stopped", name="ds", old="ds_old") in m for m in r["told"])
r = power_cut(log=False)
checks["…the same with no watch open: it is about the exit marker, not "
       "about the watch"] = r["error"] is None and hard_kill(r)
r = power_cut(on_stop=old_wrote_marker)
checks["…other way: <n>_old's stop wrote an exit marker, so it had its "
       "shutdown handler and its start may have read mine: no kill is "
       "claimed"] = (
    r["error"] is None and bool(r["daemon"].verbs("stop", "ds_old"))
    and not hard_kill(r) and not signal_line_of(r))
r = power_cut(old={"exit": 137})
checks["…other way: <n>_old was killed when the stop's timeout ran out "
       "(exit 137), it may have got anywhere meanwhile: none claimed"] = (
    r["error"] is None and bool(r["daemon"].verbs("stop", "ds_old"))
    and not hard_kill(r))
r = power_cut(old={"restarts": 1})
checks["…other way: <n>_old is not in its first life since the daemon "
       "started, an earlier one may have read the marker: none "
       "claimed"] = (
    r["error"] is None and bool(r["daemon"].verbs("stop", "ds_old"))
    and not hard_kill(r))
r = power_cut(dark_nth={"ds_old": {old_looks_before_stop(_cut) + 1}})
checks["…other way: the daemon does not say how <n>_old ended: none "
       "claimed"] = (
    r["error"] is None and bool(r["daemon"].verbs("stop", "ds_old"))
    and not hard_kill(r))
r = power_cut(refuse={"stop"})
checks["…other way: a stop the daemon refused: none claimed"] = (
    r["error"] is None and not hard_kill(r))
_boxes = {}


def _both_kept(data):
    _boxes.clear()
    _boxes.update(lay(ds=(NEW_ID, True, US),
                      ds_old=(OLD_ID, True, "always"))(data))
    return _boxes


r = start("ds", full=True, cs=_both_kept,
          prep=[log_text(K.log), version_file(V)],
          on_stop=lambda data, name: _boxes[name].update(running=True))
checks["…other way: <n>_old runs again right after the stop answered "
       "(something started it), its exit code is an older run's: none "
       "claimed"] = (
    r["error"] is None and bool(r["daemon"].verbs("stop", "ds_old"))
    and not hard_kill(r))
r = power_cut(marker=True)
checks["…other way: a clean reboot in the watch (my exit marker is there): "
       "the stop signal from outside is said, no kill"] = (
    r["error"] is None and not hard_kill(r) and signal_line_of(r))


# ── one event, one sentence: a restart while the helper still sleeps ──
# Live on all three daemons (21.12.2026): `docker restart <n>` in the
# helper's first seconds, the swap then went through, and the new
# version's start said "Restart followed an external stop signal (SIGTERM)
# … Docksentry did not restart itself" beside "updated". Driven here: the
# restarted old version's start read the self-update marker away, so the
# new version found none and took the helper's stop for one from outside.
# The marker names who wrote it now, and that container leaves it alone
# while the helper has not begun.
MARKER = "selfupdate_restart.json"
SIGNAL_LINE = EN("startup_reason_signal", signal="SIGTERM").strip()[:60]


def swap_marker(by=OLD_ID, reply=None):
    def prep(data):
        m = {"image": "repo/ds:latest", "ts": time.time() - 3}
        if by:
            m["by"] = by
        if reply:
            m["reply_to"] = reply
        with open(os.path.join(data, MARKER), "w") as f:
            json.dump(m, f)
    return prep


def stop_marker(data):
    with open(os.path.join(data, "last_exit.json"), "w") as f:
        json.dump({"reason": "signal", "signal": "SIGTERM",
                   "ts": time.time(), "done": True}, f)


def signal_line(r):
    return any(SIGNAL_LINE in m for m in r["told"])


def restarted_before_swap(log="", helper=True, by=OLD_ID):
    """The old version, restarted from outside after it started the
    helper; then, where the marker is still there, the new version's
    first start after the swap. `(old start, marker left, new start)`."""
    data = tempfile.mkdtemp(prefix="wwb-")
    try:
        _cs = dict(ds=(OLD_ID, True, US))
        if helper:
            _cs["ds_updater"] = HELPER
        r1 = start("ds", full=True, dir=data, cs=lay(**_cs),
                   prep=[swap_marker(by), stop_marker, log_text(log),
                         version_file(V)])
        left = os.path.exists(os.path.join(data, MARKER))
        r2 = start("ds", full=True, dir=data,
                   cs=lay(ds=(NEW_ID, True, US),
                          ds_old=(OLD_ID, False, "always"),
                          ds_updater=HELPER),
                   prep=[log_text(K.log), stop_marker])
        return r1, left, r2
    finally:
        import shutil
        shutil.rmtree(data, ignore_errors=True)


_r1, _left, _r2 = restarted_before_swap()
checks["the old version restarted from outside while the helper still "
       "sleeps: it leaves the self-update marker for the new version"] = (
    _r1["error"] is None and _left)
checks["…and says what stopped it, a stop signal from outside"] = (
    signal_line(_r1))
checks["…the new version's start after the swap then says no 'external "
       "stop signal … did not restart itself'"] = (
    _r2["error"] is None and not signal_line(_r2))
checks["…and takes the marker, so a later start does not read it "
       "again"] = MARKER not in _r2["data"]
_r1, _left, _r2 = restarted_before_swap(helper=False)
checks["…other way: no helper runs (it died, no swap comes): the marker "
       "is read and gone at that start, as before"] = (
    _r1["error"] is None and not _left and not signal_line(_r1))
_r1, _left, _r2 = restarted_before_swap(
    log=K.log.split(selfupdate.HELPER_WATCH_LINE)[0]
    + selfupdate.HELPER_WATCH_LINE
    + "\nSelfupdate recreate failed — rolling back\n")
checks["…other way: the helper's log is past its stop (a swap it rolled "
       "back): the start it brought back reads the marker, as before"] = (
    _r1["error"] is None and not _left and not signal_line(_r1))
_r1, _left, _r2 = restarted_before_swap(by=NEW_ID)
checks["…other way: a marker another container wrote (the version before "
       "me) is mine to read"] = _r1["error"] is None and not _left
_r1, _left, _r2 = restarted_before_swap(by=None)
checks["…other way: a marker that names nobody (an older version wrote "
       "it) is read as before"] = _r1["error"] is None and not _left
_r1, _left, _r2 = restarted_before_swap(
    log=K.log.split(selfupdate.HELPER_WATCH_LINE)[0])
checks["…the same a moment later, the helper's prep line in its log and "
       "nothing after it: the marker still waits for the new version"] = (
    _r1["error"] is None and _left and signal_line(_r1)
    and _r2["error"] is None and not signal_line(_r2))
# The marker as the real `swap` writes it, read right after the write:
# this swap's helper is refused (`_script`), and the marker is taken
# back with it.
_tmp = tempfile.mkdtemp(prefix="wwb-")
_m = {}
_real_write = selfupdate.write_marker


def _write_and_read(ctx, *a, **k):
    _real_write(ctx, *a, **k)
    try:
        with open(ctx.config.selfupdate_marker_file, encoding="utf-8") as f:
            _m.update(json.load(f))
    except (OSError, ValueError) as e:
        print(f"      → the marker of a swap: {type(e).__name__}: {e}")


selfupdate.write_marker = _write_and_read
try:
    ga["_script"](_tmp, policy=US, own_id=OLD_ID)
finally:
    selfupdate.write_marker = _real_write
    import shutil
    shutil.rmtree(_tmp, ignore_errors=True)
checks["the marker a self-update writes names the container that wrote "
       "it"] = _m.get("by") == OLD_ID and bool(_m.get("ts"))



# ── the helper's log while it still sleeps ───────────────────────────
# The same restart, the helper's log. The helper's shell opens the log
# before its first `sleep`, so the restarted old version finds it there
# and empty. It took an empty log for one nobody writes any more and
# removed it; the helper wrote on into the removed file. Measured on
# Docker 29.10.2 (22.12.2026): the file gone 0.46 s after that start,
# while the helper ran, and never back. Without the log the new version
# said "updated" at its first start, and after a reboot in the watch
# `<n>_old` had no proof to take back a version that died at every start.
PREP_ONLY = K.log.split(selfupdate.HELPER_WATCH_LINE)[0]


def helper_goes_on(before):
    """What the helper writes after that start, into the file it opened:
    the rest of a watch cut off 10 s in (`K.log`), or what `before` has
    past that. A start that removed the file took those lines with it."""
    def prep(data):
        p = os.path.join(data, LOG)
        if os.path.exists(p):
            with open(p, "a", encoding="utf-8") as f:
                f.write(before[len(K.log):] if before.startswith(K.log)
                        else K.log[len(before):] if K.log.startswith(before)
                        else K.log)
    return prep


def restart_in_sleep(then=None, log="", helper=HELPER, refuse=(),
                     policy=US, **kw):
    """The old version restarted from outside while the helper still
    sleeps (`log`: what its log holds at that moment). `then`: "new",
    the new version's first start in the watch, its pair thread held;
    "boot", a reboot in the watch that brings `<n>_old` up beside a `<n>`
    that dies at every start. Returns the old start, whether it left the
    log, the start after it, and the version file after that."""
    held = []
    real = single_instance.SPAWN
    data = tempfile.mkdtemp(prefix="wwb-")
    try:
        _cs = dict(ds=(OLD_ID, True, policy))
        if helper:
            _cs["ds_updater"] = helper
        r1 = start("ds", full=True, dir=data, cs=lay(**_cs), refuse=refuse,
                   prep=[swap_marker(), stop_marker, log_text(log),
                         version_file(V)], **kw)
        left = os.path.exists(os.path.join(data, LOG))
        r2 = None
        if then == "new":
            single_instance.SPAWN = held.append
            r2 = start("ds", full=True, dir=data,
                       cs=lay(ds=(NEW_ID, True, US),
                              ds_old=(OLD_ID, False, "always"),
                              ds_updater=HELPER),
                       prep=[helper_goes_on(log),
                             version_file("0.0.1", marker=True)])
            r2["at_start"] = (list(r2["told"]), state_version(data))
            # The watch keeps the new version: the helper is gone, its
            # log (where it is there) says kept, the pair thread runs.
            r2["daemon"].c.pop("ds_updater", None)
            helper_goes_on(log + K.log[len(log):]
                           + selfupdate.HELPER_KEPT_LINE + "\n")(data)
            single_instance.SPAWN = lambda fn: fn()
            import io
            import contextlib
            for fn in held:
                try:
                    with contextlib.redirect_stdout(io.StringIO()):
                        fn()
                except Exception as e:                      # noqa: BLE001
                    print(f"      → the held thread: "
                          f"{type(e).__name__}: {e}")
            r2["later"] = list(Bot.told)
        elif then == "boot":
            r2 = start("ds_old", full=True, dir=data,
                       cs=lay(ds=(NEW_ID, True, US, {"looping": True}),
                              ds_old=(OLD_ID, True, "always")),
                       prep=[helper_goes_on(log), stop_marker])
        return r1, left, r2, state_version(data)
    finally:
        single_instance.SPAWN = real
        import shutil
        shutil.rmtree(data, ignore_errors=True)


def state_version(data):
    try:
        with open(os.path.join(data, "version_state.json")) as f:
            return json.load(f).get("version")
    except (OSError, ValueError):
        return None


def said_updated(told):
    return any(EN("whatsnew_title", old="0.0.1", new=V) in m for m in told)


_r1, _left, _r2, _ver = restart_in_sleep("new")
checks["the old version restarted from outside while the helper still "
       "sleeps: the helper's log, still empty, stays where it is"] = (
    _r1["error"] is None and _left)
checks["…so the new version's first start finds the watch that names it "
       "and says no 'Docksentry updated' yet"] = (
    _r2["error"] is None and not said_updated(_r2["at_start"][0])
    and _r2["at_start"][1] == "0.0.1")
checks["…and says it once the watch kept it, once"] = (
    sum(1 for m in _r2["later"] if said_updated([m])) == 1 and _ver == V)
_r1, _left, _r2, _ver = restart_in_sleep("boot")
_d = _r2["daemon"]
checks["…and after a reboot in the watch <n>_old has the proof: it takes "
       "the version back from a <n> that dies at every start"] = (
    _r2["error"] is None and "ds" in _d.c and _d.c["ds"]["Id"] == OLD_ID
    and "ds_old" not in _d.c)
checks["…says so"] = any(
    EN("pair_rolled_back", name="ds", new="?", old=f"v{V}")[:60] in m
    for m in _r2["told"])
checks["…and the version that died is left out of the automatic "
       "self-update"] = bool(_r2["refused"])
_r1, _left, _r2, _ver = restart_in_sleep(log=PREP_ONLY)
checks["…the same a moment later, the helper's prep line written and "
       "nothing after it: the log stays"] = (
    _r1["error"] is None and _left)
_r1, _left, _r2, _ver = restart_in_sleep(refuse={"inspect:ds_updater"})
checks["…the daemon does not say whether the helper runs: the empty log "
       "stays too, the next start asks again"] = (
    _r1["error"] is None and _left)
# The prep-line log and one question without an answer, whichever it is.
# The start asks the daemon about the helper several times (the pair
# check, the rollback note, the marker, the history row, the log itself)
# and about itself three times. The log went where the pair check's look
# was answered and the one in front of the unlink was not.
_base = restart_in_sleep(log=PREP_ONLY)[0]["daemon"].asked_of
_gone = []
for _ref, _n in sorted(_base.items()):
    for _k in range(1, _n + 1):
        _r1, _left, _r2, _ver = restart_in_sleep(
            log=PREP_ONLY, dark_nth={_ref: {_k}})
        if _r1["error"] is not None or not _left:
            _gone.append((_ref[:12], _k, _r1["error"]))
if _gone:
    print(f"      → the log went with no answer to: {_gone}")
checks["…the prep-line log stays whichever single question of that start "
       "gets no answer: about the helper (the pair check heard that it "
       "runs), or about my own container"] = (
    _base.get("ds_updater", 0) >= 2 and len(_base) >= 2 and not _gone)
_r1, _left, _r2, _ver = restart_in_sleep(
    log=PREP_ONLY, helper=None,
    dark_nth={"ds_updater": set(range(2, 9))})
checks["…other way: the pair check heard that no helper runs, later "
       "questions get no answer: the swap was cut off, that log goes"] = (
    _r1["error"] is None and not _left)
_r1, _left, _r2, _ver = restart_in_sleep(helper=None)
checks["…other way: no helper runs (it died in its sleep, nobody writes "
       "that log): the empty log goes at that start, as before"] = (
    _r1["error"] is None and not _left)
_r1, _left, _r2, _ver = restart_in_sleep(helper=(HELPER_ID, False, "no"))
checks["…other way: a helper that is there and stopped: goes too"] = (
    _r1["error"] is None and not _left)
_failed = PREP_ONLY + selfupdate.HELPER_BACKUP_FAILED_LINE + "\n"
_r1, _left, _r2, _ver = restart_in_sleep(log=_failed, policy="always")
checks["…other way: the helper's log is past its stop (a rename the "
       "daemon refused, the helper in its last step): taken and said at "
       "the start it brought back, as before"] = (
    _r1["error"] is None and not _left
    and any(EN("selfupdate_not_happened_start", version=V) in m
            and selfupdate.HELPER_BACKUP_FAILED_LINE in m
            for m in _r1["told"]))
_r1, _left, _r2, _ver = restart_in_sleep(
    log=K.log.split(selfupdate.HELPER_WATCH_LINE)[0]
    + selfupdate.HELPER_WATCH_LINE
    + "\nSelfupdate recreate failed — rolling back\n", policy="always")
checks["…other way: a create that failed, the helper still at its "
       "rollback: taken and said too"] = (
    _r1["error"] is None and not _left
    and any("rolling back" in m for m in _r1["told"]))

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



# The log line of the start that was rolled back to, in front of the
# helper's output: it said "the new version did not stay up" for every
# reason, beside a message that says the version did not crash.
def rolled_back_start(reason):
    def note(data):
        with open(os.path.join(data, "selfupdate_rolled_back.json"),
                  "w", encoding="utf-8") as f:
            json.dump({"version": "9.9.9", "image": "repo/ds:9.9.9",
                       "image_id": "sha256:" + "ef" * 32,
                       "reason": reason}, f)
    return start("ds", full=True, cs=lay(ds=(OLD_ID, True, US)),
                 prep=[note, log_text(e2.log), version_file(V)])


def log_line(r):
    return next((ln for ln in r["out"].splitlines()
                 if ln.startswith("Self-update rolled back")), "")


r = rolled_back_start(RESTARTED_OUTSIDE)
checks["the rolled-back start's log line after two restarts from outside "
       "says that, not 'did not stay up'"] = (
    r["error"] is None and "outside" in log_line(r)
    and "did not stay up" not in log_line(r))
r = rolled_back_start("noanswer")
checks["…after a daemon that gave no answer it says so, not 'did not stay "
       "up'"] = (
    r["error"] is None and "no answer" in log_line(r)
    and "did not stay up" not in log_line(r))
r = rolled_back_start("exited")
checks["…other way: a version that died is still 'did not stay up', with "
       "the helper's output under it"] = (
    r["error"] is None and "did not stay up" in log_line(r)
    and "helper output" in log_line(r))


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


# The one death a cut-off watch forgives, seen while it is down: a look
# that finds the container stopped with the count risen and not
# `restarting`. The branch in `stays_up` is written for what Podman shows
# in a loop (one `stopped`, never `restarting`); nothing drove it.
def stay_states(*rows, **kw):
    """`rows`: (from second, status, RestartCount, started second)."""
    t = [0.0]

    def run(args, timeout=None, **_):
        row = [x for x in rows if x[0] <= t[0]][-1]
        return CP(0, f"{row[1]} {row[2]} 2026-12-03T09:00:{row[3]:06.3f}Z "
                     f"none\n")
    return selfupdate.stays_up(run, "ds", clock=lambda: t[0],
                               sleep=lambda s: t.__setitem__(0, t[0] + s),
                               **kw)


_DOWN_ONCE = ((0, "running", 0, 0), (4, "exited", 1, 0),
              (6, "running", 1, 5))
_up, _why = stay_states(*_DOWN_ONCE, cut_off=True,
                        come_up=selfupdate.COME_UP_SECONDS)
checks["stays_up with the proof: one death, seen while the container is "
       "down (count 1, not `restarting`), is forgiven: it comes up again "
       "and stays"] = _up is True and _why == ""
_up, _why = stay_states(*_DOWN_ONCE)
checks["…other way: without the proof the same look is `exited`"] = (
    _up is False and _why == "exited")
_up, _why = stay_states((0, "running", 0, 0), (4, "exited", 2, 0),
                        (6, "running", 2, 5), cut_off=True,
                        come_up=selfupdate.COME_UP_SECONDS)
checks["…other way: down with a count of 2 is two deaths: `restarted`"] = (
    _up is False and _why == "restarted")
_up, _why = stay_states((0, "running", 0, 0), (4, "exited", 1, 0),
                        cut_off=True, come_up=selfupdate.COME_UP_SECONDS)
checks["…other way: down after that one death and not back within the "
       "come-up time: `exited`"] = _up is False and _why == "exited"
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


# …and once the start is through, a SIGTERM is the shutdown handler's:
# it writes the exit marker the next start reads, sets what the
# self-update asks about a stop (`selfupdate.stopping`), and ends the
# services in order. The early handler above made the loss of that
# registration silent: the process still ends with code 0.
def late_term():
    """main.py in a process of its own (no docker on the path, ntfy as
    its only channel), a SIGTERM once it says it has started. `(reached,
    return code, what it printed, the exit marker)`."""
    import shutil
    import threading
    tmp = tempfile.mkdtemp(prefix="wwb-term-")
    fbin = os.path.join(tmp, "bin")
    data = os.path.join(tmp, "data")
    os.makedirs(fbin)
    os.makedirs(data)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("BOT_TOKEN", "CHAT_ID", "WEB_UI", "DISCORD",
                                "WEBHOOK", "SMTP", "NTFY", "GOTIFY",
                                "MATRIX", "APPRISE", "CHANNEL_",
                                "DOCKER_HOST"))}
    env.update(PATH=fbin, DATA_DIR=data, HOME=data, PYTHONUNBUFFERED="1",
               PYTHONDONTWRITEBYTECODE="1",
               NTFY_URL="https://ntfy.invalid/t")
    p = subprocess.Popen([sys.executable, os.path.join(APP, "main.py")],
                         env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, start_new_session=True)
    seen = []

    def _read():
        for raw in p.stdout:
            seen.append(raw.decode("utf-8", "replace"))
    reader = threading.Thread(target=_read, daemon=True)
    reader.start()
    try:
        t0 = time.monotonic()
        while time.monotonic() - t0 < 40 and p.poll() is None:
            if any("Docksentry started" in x for x in seen):
                break
            time.sleep(0.1)
        reached = any("Docksentry started" in x for x in seen)
        time.sleep(0.5)
        p.send_signal(signal.SIGTERM)
        try:
            rc = p.wait(timeout=30)
        except subprocess.TimeoutExpired:
            rc = None
        reader.join(5)
        try:
            with open(os.path.join(data, "last_exit.json"),
                      encoding="utf-8") as f:
                marker = json.load(f)
        except (OSError, ValueError):
            marker = None
        return reached, rc, "".join(seen), marker
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        p.wait()
        shutil.rmtree(tmp, ignore_errors=True)


_reached, _rc, _out, _marker = late_term()
if not _reached:
    print(f"      → the start did not get to 'Docksentry started': "
          f"{_out[-300:]!r}")
checks["a SIGTERM after the start is through goes to the shutdown "
       "handler: it leaves the exit marker of a finished stop"] = (
    _reached and isinstance(_marker, dict)
    and _marker.get("reason") == "signal"
    and _marker.get("signal") == "SIGTERM" and _marker.get("done") is True)
checks["…and the services are shut down in order before the process "
       "ends"] = (
    _reached and _rc is not None and "Shutdown complete." in _out)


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


# ── the pair thread stops <n>_old: no word about my previous run ─────
# The thread looks at the pair long after my start read the exit marker
# away. A missing marker says nothing about my previous run there, and
# the log line claimed it had ended without a clean stop.
def thread_stops_old():
    """`ds` starts with its exit marker there, `ds_old` beside it, the
    helper watching; then the helper is gone, its log says kept, and the
    held pair thread runs."""
    import contextlib
    import io
    import shutil
    held = []
    real = single_instance.SPAWN
    data = tempfile.mkdtemp(prefix="wwb-")
    try:
        single_instance.SPAWN = held.append
        r = start("ds", full=True, dir=data,
                  cs=lay(ds=(NEW_ID, True, US),
                         ds_old=(OLD_ID, True, "always"),
                         ds_updater=HELPER),
                  prep=[log_text(K.log), version_file("0.0.1", marker=True)])
        d = r["daemon"]
        d.c.pop("ds_updater", None)
        with open(os.path.join(data, LOG), "a", encoding="utf-8") as f:
            f.write(selfupdate.HELPER_KEPT_LINE + "\n")
        before = len(d.calls)
        buf = io.StringIO()
        single_instance.SPAWN = lambda fn: fn()
        for fn in held:
            try:
                with contextlib.redirect_stdout(buf):
                    fn()
            except Exception as e:                          # noqa: BLE001
                print(f"      → the held thread: {type(e).__name__}: {e}")
        after = d.calls[before:]
        stop = [i for i, a in enumerate(after) if a[:1] == ["stop"]]
        return r, d, buf.getvalue(), (
            after[stop[0] + 1:] if stop else None), len(held)
    finally:
        single_instance.SPAWN = real
        shutil.rmtree(data, ignore_errors=True)


_r, _d, _out, _after_stop, _held = thread_stops_old()
checks["pair thread: <n>_old still runs when the helper is gone: the "
       "thread stops it"] = (
    _r["error"] is None and _held == 1 and _after_stop is not None
    and _d.verbs("stop", "ds_old") and not _d.c["ds_old"]["running"])
checks["…and its log says nothing about my previous run: the exit marker "
       "went at my start, long before"] = (
    _after_stop is not None and "no exit marker" not in _out
    and "without a clean stop" not in _out)
checks["…nor asks the daemon how <n>_old ended"] = (
    _after_stop is not None
    and not [a for a in _after_stop
             if a[:1] == ["inspect"] and "--format" not in a
             and a[-1] == "ds_old"])


# ── <n>_old at a boot: the helper question, on the daemon's word ─────
def open_row(cid=OLD_ID):
    """The history row as `selfupdate.save_history` writes it."""
    def prep(data):
        with open(os.path.join(data, "update_history.json"), "w",
                  encoding="utf-8") as f:
            json.dump([{"timestamp": "2026-12-22 10:00:00",
                        "container": "ds",
                        "image": "ghcr.io/x/docksentry:latest",
                        "success": True, "container_id": cid,
                        "detail": f"🗓️ a → b (selfupdate v{V} → ?)"}], f)
    return prep


NOT_HAPPENED = EN("selfupdate_not_happened_start", version=V)


def last_row(r):
    return (r["history"] or [{}])[-1]


def boot_as_old(ds, **kw):
    return start("ds_old", full=True,
                 cs=lay(ds=ds, ds_old=(OLD_ID, True, "always")),
                 prep=[log_text(K.log), open_row()], **kw)


r = boot_as_old((NEW_ID, False, US), dark_nth={"ds_updater": {1}})
_d = r["daemon"]
checks["a reboot in the watch, <n> not up at <n>_old's first look, and the "
       "first question about the helper gets no answer: asked again, no "
       "helper runs, and <n>_old takes the version back"] = (
    r["error"] is None and "ds" in _d.c and _d.c["ds"]["Id"] == OLD_ID
    and "ds_old" not in _d.c and len(helper_asks(r)) >= 2)
checks["…it says the take-back, never 'the swap never took place'"] = (
    any(EN("pair_rolled_back", name="ds", new="v9.9.9", old=f"v{V}")[:60]
        in m for m in r["told"])
    and not any(NOT_HAPPENED[:40] in m for m in r["told"]))
checks["…and the history row says rolled back, not 'did not happen'"] = (
    last_row(r).get("success") is False
    and str(last_row(r).get("detail", "")).endswith("rolled back"))
r = boot_as_old((NEW_ID, False, US, {"up_after": 3}),
                dark_nth={"ds_updater": {1}})
checks["…the same with a <n> the daemon starts a moment later and that "
       "stays up: watched, and <n>_old steps down"] = (
    r["error"] is None and r["exit"] == 0
    and r["daemon"].c["ds"]["Id"] == NEW_ID
    and r["daemon"].c["ds_old"]["policy"] == "no"
    and not r["daemon"].verbs("rm"))
r = boot_as_old((NEW_ID, False, US), refuse={"inspect:ds_updater"})
checks["…no answer about the helper at all: nothing touched, the helper's "
       "log stays for the next start, and nothing is said or written "
       "about a swap that did not happen"] = (
    r["error"] is None and r["reached"]
    and not [a for a in r["daemon"].calls
             if a[0] in ("rm", "rename", "stop", "update", "start")]
    and LOG in r["data"]
    and not any(NOT_HAPPENED[:40] in m for m in r["told"])
    and last_row(r).get("success") is True)
# Nothing looks again in that run, and the start says only "started"
# (docs/updates.md, Known limits). What the docs tell people to do then,
# a restart of <n>_old once the daemon answers:
_data = tempfile.mkdtemp(prefix="wwb-")
try:
    r = boot_as_old((NEW_ID, False, US), refuse={"inspect:ds_updater"},
                    dir=_data)
    r2 = start("ds_old", full=True, dir=_data,
               cs=lay(ds=(NEW_ID, False, US),
                      ds_old=(OLD_ID, True, "always")))
finally:
    import shutil
    shutil.rmtree(_data, ignore_errors=True)
checks["…that start says nothing but 'started', and the next start of "
       "<n>_old, with a daemon that answers, takes the version back"] = (
    len(r["told"]) == 1 and r2["error"] is None
    and "ds_old" not in r2["daemon"].c
    and r2["daemon"].c["ds"]["Id"] == OLD_ID
    and any(EN("pair_rolled_back", name="ds", new="v9.9.9",
               old=f"v{V}")[:60] in m for m in r2["told"]))
r = start("ds_old", full=True,
          cs=lay(ds=(NEW_ID, False, US), ds_old=(OLD_ID, True, "always"),
                 ds_updater=HELPER),
          prep=[log_text(K.log), open_row()])
checks["…other way: the daemon says the helper runs and <n> is not up: its "
       "rollback comes, <n>_old starts and touches nothing"] = (
    r["error"] is None and r["reached"]
    and not [a for a in r["daemon"].calls
             if a[0] in ("rm", "rename", "stop", "update", "start")]
    and last_row(r).get("success") is True
    and not any(NOT_HAPPENED[:40] in m for m in r["told"]))


# ── "did not happen" is not said by a renamed old container ──────────
# The open row always carries the old container's id. Running as
# `<n>_old` beside a `<n>` with the helper gone, that read as "the swap
# never took place … updates can be started again", beside a `<n>` that
# kept restarting.
r = start("ds_old", full=True,
          cs=lay(ds=(NEW_ID, True, US, {"looping": True}),
                 ds_old=(OLD_ID, True, "always")),
          prep=[open_row()])
checks["<n>_old beside a <n> that keeps restarting, the helper's log gone: "
       "nothing touched, and the start does not say the swap never took "
       "place"] = (
    r["error"] is None and r["reached"]
    and not [a for a in r["daemon"].calls
             if a[0] in ("rm", "rename", "stop", "update", "start")]
    and not any(NOT_HAPPENED[:40] in m for m in r["told"]))
checks["…and the history row is left as it is"] = (
    last_row(r).get("success") is True
    and str(last_row(r).get("detail", "")).endswith("→ ?)"))
r = start("ds", full=True, cs=lay(ds=(OLD_ID, True, US)),
          prep=[open_row()])
checks["…other way: under my own name, my id in the row and no helper, no "
       "log: the swap did not happen, said and written as before"] = (
    r["error"] is None
    and any(NOT_HAPPENED[:40] in m for m in r["told"])
    and "did not happen" in str(last_row(r).get("detail", "")))


# ── taken back by hand (the four commands of docs/updates.md) ────────
# The watch was cut off, somebody removed `<n>`, renamed `<n>_old` back
# and started it. The helper's log still names me as the old container
# and the new one as made. The start said the self-update had been cut
# off before the new version started, and the row read "did not happen".
CUT_SHORT = EN("selfupdate_cut_short_start", version=V, name="ds")


def by_hand(policy, log=None, **kw):
    return start("ds", full=True, cs=lay(ds=(OLD_ID, True, policy)),
                 prep=[log_text(K.log if log is None else log), open_row(),
                       version_file("9.9.9")], **kw)


for _pol in ("always", US):
    r = by_hand(_pol)
    checks[f"taken back by hand ({_pol}): the start does not say the "
           f"self-update was cut off before the new version started"] = (
        r["error"] is None
        and not any(CUT_SHORT[:50] in m for m in r["told"])
        and not any(NOT_HAPPENED[:40] in m for m in r["told"]))
    checks[f"…({_pol}) the history row says rolled back, not 'did not "
           f"happen'"] = (
        last_row(r).get("success") is False
        and str(last_row(r).get("detail", "")).endswith("rolled back")
        and "did not happen" not in str(last_row(r).get("detail", "")))
    checks[f"…({_pol}) my owner's policy is back and the helper's log is "
           f"closed, so the next start says nothing about it either"] = (
        r["daemon"].c["ds"]["policy"] == US and LOG not in r["data"])
r = by_hand(US, log=PREP_ONLY)
checks["…other way: a helper that died before it stopped me (its prep "
       "line and nothing after it): cut off before the new version "
       "started, said and written so"] = (
    r["error"] is None and any(CUT_SHORT[:50] in m for m in r["told"])
    and "did not happen" in str(last_row(r).get("detail", "")))
r = by_hand(US, log=K.log.split(NEW_ID)[0])
checks["…other way: a helper that died after its watch line, before the "
       "new container was made: cut off before the new version started "
       "too"] = (
    r["error"] is None and any(CUT_SHORT[:50] in m for m in r["told"])
    and "did not happen" in str(last_row(r).get("detail", "")))


# The helper's log was closed in the pair check, and the row was settled
# about 450 lines later in the start, after more daemon calls. A kill in
# between left the row open with the log gone, and the next start said
# "did not happen" after all.
def by_hand_killed():
    """The by-hand start, killed at the first daemon call after the
    helper's log is gone, and the next start on the same data."""
    import shutil
    data = tempfile.mkdtemp(prefix="wwb-")
    real_run = Daemon._run

    def _run(self, args, *, timeout=None, **kw):
        if LOG not in os.listdir(data):
            self.calls.append(list(args))
            raise go["Killed"]()
        return real_run(self, args, timeout=timeout, **kw)
    Daemon._run = _run
    try:
        first = by_hand(US, dir=data)
    finally:
        Daemon._run = real_run
    try:
        return first, start("ds", full=True, cs=lay(ds=(OLD_ID, True, US)),
                            dir=data)
    finally:
        shutil.rmtree(data, ignore_errors=True)


r, r2 = by_hand_killed()
checks["taken back by hand, the start killed right after the helper's log "
       "was closed: the history row says rolled back by then"] = (
    r.get("killed") is True and r["told"] == [] and LOG not in r["data"]
    and last_row(r).get("success") is False
    and str(last_row(r).get("detail", "")).endswith("rolled back"))
checks["…and the next start does not say the swap never took place"] = (
    r2["error"] is None and r2["reached"]
    and not any(NOT_HAPPENED[:40] in m for m in r2["told"])
    and not any(CUT_SHORT[:50] in m for m in r2["told"])
    and "did not happen" not in str(last_row(r2).get("detail", ""))
    and str(last_row(r2).get("detail", "")).endswith("rolled back"))


# The history file cannot be written (the disk is full). The helper's log
# is the only thing that says the new container was made, and it was
# closed all the same: the next start found a row still open and no log,
# and said the swap never took place.
def by_hand_disk_full():
    """The by-hand start with `update_history.json` unwritable, and the
    next start on the same data with the disk back."""
    import errno
    import shutil
    import container_store
    data = tempfile.mkdtemp(prefix="wwb-")
    real_write = container_store.atomic_write_json

    def full(path, *a, **kw):
        if str(path).endswith("update_history.json"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(path, *a, **kw)
    container_store.atomic_write_json = full
    try:
        first = by_hand(US, dir=data)
    finally:
        container_store.atomic_write_json = real_write
    try:
        return first, start("ds", full=True, cs=lay(ds=(OLD_ID, True, US)),
                            dir=data)
    finally:
        shutil.rmtree(data, ignore_errors=True)


r, r2 = by_hand_disk_full()
checks["taken back by hand, the history file cannot be written: the "
       "helper's log stays for the next start"] = (
    r["error"] is None and LOG in r["data"]
    and not any(CUT_SHORT[:50] in m for m in r["told"]))
checks["…and the next start, the disk back, settles the row as rolled "
       "back and closes the log; it does not say the swap never took "
       "place"] = (
    r2["error"] is None and LOG not in r2["data"]
    and not any(NOT_HAPPENED[:40] in m for m in r2["told"])
    and not any(CUT_SHORT[:50] in m for m in r2["told"])
    and "did not happen" not in str(last_row(r2).get("detail", ""))
    and str(last_row(r2).get("detail", "")).endswith("rolled back"))


def rolled_row(data):
    open_row()(data)
    path = os.path.join(data, "update_history.json")
    with open(path, encoding="utf-8") as f:
        rows = json.load(f)
    rows[-1]["success"] = False
    rows[-1]["detail"] += " — rolled back"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rows, f)


r = start("ds", full=True, cs=lay(ds=(OLD_ID, True, US)),
          prep=[log_text(K.log), rolled_row, version_file("9.9.9")])
checks["…a kill the other side of it, the row settled and the log still "
       "there: the next start closes the log, says nothing about a swap "
       "and leaves the row"] = (
    r["error"] is None and LOG not in r["data"]
    and not any(NOT_HAPPENED[:40] in m for m in r["told"])
    and not any(CUT_SHORT[:50] in m for m in r["told"])
    and str(last_row(r).get("detail", "")).endswith("→ ?) — rolled back"))


# ── the start the helper rolled back to, with no word on who I am ────
def after_rollback(**kw):
    def note(data):
        with open(os.path.join(data, "selfupdate_rolled_back.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"version": "9.9.9", "image": "repo/ds:9.9.9",
                       "image_id": "sha256:" + "ef" * 32,
                       "reason": "exited"}, f)
    return start("ds", full=True, cs=lay(ds=(OLD_ID, True, US)),
                 prep=[note, log_text(_CRASH.log), open_row()], **kw)


_CRASH = drive("crash", policy=US, own_id=OLD_ID, run_id=NEW_ID)
_ctl = after_rollback()
checks["the start the helper rolled back to marks the row rolled back "
       "(control)"] = (
    _ctl["error"] is None
    and str(last_row(_ctl).get("detail", "")).endswith("rolled back"))
_open = []
for _ref, _n in sorted(_ctl["daemon"].asked_of.items()):
    for _k in range(1, _n + 1):
        r = after_rollback(dark_nth={_ref: {_k}})
        if r["error"] is not None or not str(
                last_row(r).get("detail", "")).endswith("rolled back"):
            _open.append((_ref[:12], _k, r["error"],
                          str(last_row(r).get("detail", ""))[-24:]))
if _open:
    print(f"      → the row was not marked with no answer to: {_open}")
checks["…also where one question of that start gets no answer, whichever "
       "it is: the helper's log names the container it went back to"] = (
    len(_ctl["daemon"].asked_of) >= 1 and not _open)


# ── a <n> the daemon could not start at the boot ─────────────────────
# `<n>` and `<n>_old` have the same published ports, so a daemon start
# brings up only one of them (measured, Docker 29.10.2, 23.12.2026: the
# other stays exited with the reason in State.Error, RestartCount 0).
# Where `<n>_old` got them, `<n>` not coming up says nothing about its
# version: the image was left out and the sentence said it did not stay
# up.
PORT = ("failed to set up container networking: driver failed programming "
        "external connectivity on endpoint ds (9f0a3b3c): Bind for "
        "0.0.0.0:8080 failed: port is already allocated")
_ins0 = Daemon._ins


def _ins_with_error(name, c):
    out = _ins0(name, c)
    if c.get("error"):
        out["State"]["Error"] = c["error"]
    return out


Daemon._ins = staticmethod(_ins_with_error)
try:
    r = boot_as_old((NEW_ID, False, US, {"error": PORT}))
    _d = r["daemon"]
    checks["a reboot in the watch, <n>_old got the published port and the "
           "daemon could not start <n>: <n>_old takes the name back"] = (
        r["error"] is None and "ds" in _d.c and _d.c["ds"]["Id"] == OLD_ID
        and "ds_old" not in _d.c)
    checks["…that image is not left out of the automatic self-update: "
           "nobody saw it fail"] = r["refused"] is None
    checks["…and the sentence shows the daemon's own words for it"] = any(
        "port is already allocated" in m for m in r["told"])
    checks["…without the line about the image being left out"] = not any(
        EN("selfupdate_not_alive_skip")[:40] in m for m in r["told"])
    # That sentence still read as a verdict: "and it did not stay up",
    # then the helper's line for a death with my own word for the reason
    # in it, "(start_refused: failed to set up container networking …)".
    _port = [m for m in r["told"] if "port is already allocated" in m]
    checks["…not as a version that did not stay up, and without the "
           "helper's line for a death"] = bool(_port) and not any(
        "did not stay up" in m or selfupdate.HELPER_NOT_UP_LINE in m
        for m in _port)
    checks["…without my own word for the reason"] = bool(_port) and not any(
        "start_refused" in m or "start refused" in m for m in r["told"])
    checks["…it says that this is nothing against the new version, which "
           "is not left out and can be taken again"] = any(
        EN("pair_rolled_back_start_refused", new="v9.9.9", old=f"v{V}")
        in m and "not left out" in m for m in _port)
    checks["…the daemon's words stand alone in the block under it"] = any(
        EN("pair_rolled_back_log", detail=PORT) in m for m in _port)
    r = boot_as_old((NEW_ID, False, US))
    checks["…other way: a <n> that is not up and no word from the daemon "
           "why: taken back and left out, as before"] = (
        r["error"] is None and r["daemon"].c["ds"]["Id"] == OLD_ID
        and bool(r["refused"]))
    r = boot_as_old((NEW_ID, False, US, {"error": PORT, "restarts": 2}))
    checks["…other way: a <n> that was up in this daemon life and died "
           "(RestartCount above 0): an old error does not excuse it"] = (
        r["error"] is None and r["daemon"].c["ds"]["Id"] == OLD_ID
        and bool(r["refused"]))
finally:
    Daemon._ins = staticmethod(_ins0)

_res = {"rolled_back": True, "name": "ds", "new": "v3.0.1",
        "why": f"{getattr(selfupdate, 'START_REFUSED', 'start_refused')}: "
               f"{PORT}"}
_sentence = EN("pair_rolled_back_start_refused", new="v3.0.1", old=f"v{V}")
for _extra, _label in (({}, ""), ({"before": True}, ", at a later start"),
                       ({"renamed": False, "running": "ds_old"},
                        ", the rename not confirmed")):
    _m = single_instance.message(EN, dict(_res, **_extra))
    checks[f"take-back from a <n> the daemon could not start{_label}: its "
           f"own sentence, no 'did not stay up', no word of mine"] = (
        _sentence in _m and "{" not in _sentence
        and "did not stay up" not in _m and "start_refused" not in _m
        and EN("pair_rolled_back_log", detail=PORT) in _m)
_m = single_instance.message(EN, dict(_res, renamed=False, running="ds_old"))
checks["…a <n> the daemon could not start, the rename not confirmed: it "
       "says how to rename it"] = (
    EN("pair_rename_unconfirmed", running="ds_old", name="ds") in _m)
checks["…'at this start' is not said: the sentence is the same at a later "
       "one"] = "at this start" not in _sentence
_en_refused = json.load(open(os.path.join(APP, "lang", "en.json"),
                             encoding="utf-8")).get(
    "pair_rolled_back_start_refused", "")
for lang in sorted(f[:-5] for f in os.listdir(os.path.join(APP, "lang"))
                   if f.endswith(".json")):
    dd = json.load(open(os.path.join(APP, "lang", f"{lang}.json"),
                        encoding="utf-8"))
    s_ = dd.get("pair_rolled_back_start_refused", "")
    checks[f"{lang}: the could-not-start sentence names both versions, in "
           f"its own language"] = (
        "{new}" in s_ and "{old}" in s_ and s_.startswith("⚠️")
        and s_.count("{") == 2
        and (lang == "en" or s_ != _en_refused))


# ── no answer about my own container at the start ────────────────────
# Both come up after a reboot in the watch, and the daemon is still busy
# when the start asks who it is. Nothing looked at the pair again in
# that process: `<n>` and `<n>_old` ran on side by side.
def silent_boot(me, n, helper_log=True, gone=False):
    """A start of `me` with both up; the daemon gives no answer to the
    first `n` calls. The pair thread is held and run afterwards.
    `gone`: once the daemon answers, it has no container that is `me`
    (as an endpoint on another machine, or a run outside a container).
    `r["start_calls"]`: how many daemon calls the start itself made."""
    import contextlib
    import io
    import shutil
    held = []
    real = single_instance.SPAWN
    data = tempfile.mkdtemp(prefix="wwb-")
    count = {"n": 0}
    real_run = Daemon._run

    def _run(self, args, *, timeout=None, **kw):
        count["n"] += 1
        if count["n"] <= n:
            self.calls.append(list(args))
            raise subprocess.TimeoutExpired(args, timeout or 10)
        if gone:
            self.c.pop(me, None)
        return real_run(self, args, timeout=timeout, **kw)
    Daemon._run = _run
    try:
        single_instance.SPAWN = held.append
        r = start(me, full=True, dir=data,
                  cs=lay(ds=(NEW_ID, True, US),
                         ds_old=(OLD_ID, True, "always")),
                  prep=([log_text(K.log)] if helper_log else [])
                  + [version_file(V, marker=True)])
        buf = io.StringIO()
        r["start_calls"] = len(r["daemon"].calls)
        single_instance.SPAWN = lambda fn: fn()
        # The thread asks who I am as the start did: by the hostname the
        # start had (the harness takes it back after `main`).
        _host = os.environ.get("HOSTNAME")
        os.environ["HOSTNAME"] = (NEW_ID if me == "ds" else OLD_ID)[:12]
        _cb = go["container_backend"]
        _backend = _cb._default_backend
        _cb._default_backend = r["daemon"]
        try:
            for fn in held:
                try:
                    with contextlib.redirect_stdout(buf):
                        fn()
                except Exception as e:                      # noqa: BLE001
                    print(f"      → the held thread: "
                          f"{type(e).__name__}: {e}")
        finally:
            _cb._default_backend = _backend
            if _host is None:
                os.environ.pop("HOSTNAME", None)
            else:
                os.environ["HOSTNAME"] = _host
        return r, len(held), buf.getvalue()
    finally:
        Daemon._run = real_run
        single_instance.SPAWN = real
        shutil.rmtree(data, ignore_errors=True)


def dark_calls_to_self(me):
    """How many daemon calls the start of `me` makes before the pair
    check has its answer about its own container."""
    r, _, _ = silent_boot(me, 0)
    for i, a in enumerate(r["daemon"].calls):
        if a[:1] == ["inspect"] and "--format" not in a:
            return i + 1
    return 0


_n = dark_calls_to_self("ds")
r, _held, _out = silent_boot("ds", _n)
_d = r["daemon"]
checks["a boot with both up and no answer about my own container: the "
       "start goes on, nothing touched"] = (
    _n >= 1 and r["error"] is None and r["reached"]
    and "no answer about my own container" in r["out"])
checks["…and one thread asks again; with an answer it stops <n>_old "
       "beside me"] = (
    _held == 1 and bool(_d.verbs("stop", "ds_old"))
    and not _d.c["ds_old"]["running"] and _d.c["ds"]["running"])
checks["…never removed: <n>_old is the only copy of the version before"] = (
    "ds_old" in _d.c and not _d.verbs("rm"))
r, _held, _out = silent_boot("ds_old", dark_calls_to_self("ds_old"))
_d = r["daemon"]
checks["…the same start as <n>_old: it asks again too, and does nothing "
       "from the thread: stepping down belongs to a start"] = (
    r["error"] is None and r["reached"] and _held == 1
    and not [a for a in _d.calls
             if a[0] in ("rm", "rename", "stop", "update", "start")]
    and "nothing done from here" in _out)

# A daemon that answers and has no container that is me is an answer,
# not a silence: the endpoint is another machine, or I run outside a
# container. The thread that asks again was started there too, and made
# 204 looks (612 daemon calls) over 17 minutes at every start before it
# gave up.
r, _held, _out = silent_boot("ds", 0, gone=True)
_d = r["daemon"]
checks["a daemon that answers and does not have my container: the start "
       "goes on and no thread asks again"] = (
    r["error"] is None and r["reached"] and _held == 0
    and len(_d.calls) == r["start_calls"])
checks["…the log says that the daemon answered, not that it did not"] = (
    sum("Single-instance check" in ln for ln in r["out"].splitlines()) == 1
    and "has no container that is me" in r["out"]
    and "did not answer" not in r["out"]
    and "gave up asking" not in r["out"] + _out)
r, _held, _out = silent_boot("ds", _n, gone=True)
_d = r["daemon"]
_looks = [a for a in _d.calls[r["start_calls"]:]]
checks["no answer at the start, and the thread's first look hears that "
       "the daemon does not have my container: it ends there"] = (
    r["error"] is None and _held == 1 and 1 <= len(_looks) <= 4
    and "gave up asking" not in _out
    and "has no container that is me" in _out
    and not [a for a in _d.calls
             if a[0] in ("rm", "rename", "stop", "update", "start")])


# What `inspect_self` keeps of the resolver's answer for that.
def said_not_here(found):
    from update_checker import UpdateChecker
    real = UpdateChecker._resolve_own_full
    UpdateChecker._resolve_own_full = staticmethod(lambda run=None: found)
    try:
        return single_instance._ask_self(UpdateChecker.inspect_self)
    finally:
        UpdateChecker._resolve_own_full = real


checks["'not here' is only the daemon's full answer with nobody that "
       "fits"] = safe(lambda: said_not_here(("", False, True))
                      == (None, True))
checks["…other way: a question that got no answer is not 'not here'"] = (
    safe(lambda: said_not_here(("", False, False)) == (None, False)))
checks["…other way: several that fit and none picked (<n> and <n>_old "
       "behind one VPN) is not 'not here' either: one of them may be "
       "gone at the next look"] = safe(
    lambda: said_not_here(("", True, True)) == (None, False))
checks["…other way: a stand-in that says nothing about it counts as no "
       "answer, whatever the look before it heard"] = safe(
    lambda: said_not_here(("", False, True)) == (None, True)
    and single_instance._ask_self(lambda: None) == (None, False))


# ── two branches nothing held ────────────────────────────────────────
# A swap known undone leaves the open row of another container alone.
def settled_undone(cid):
    d = tempfile.mkdtemp(prefix="wwb-")
    try:
        open_row(cid)(d)
        path = os.path.join(d, "update_history.json")
        out = selfupdate.settle_history_row(
            path, V, "ds", OLD_ID, lambda: False, "", undone=True)
        with open(path, encoding="utf-8") as f:
            return out, json.load(f)[-1]
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)


_out, _row = settled_undone("12" * 32)
checks["a swap known undone: the open row of another container is left "
       "as it is"] = (
    _out == "" and _row["success"] is True
    and _row["detail"].endswith("→ ?)"))
_out, _row = settled_undone(OLD_ID)
checks["…other way: my own row is marked 'did not happen'"] = (
    _out == "not_happened" and _row["success"] is False)


# "Did not happen" and its sisters reach whoever asked in private.
def say_everywhere(reply_to):
    told, private = [], []
    ctx = types.SimpleNamespace(
        t=EN, _swap_in_flight=True,
        tell=lambda text, skip=(): told.append((text, tuple(skip))),
        send_message=lambda text, **k: private.append(text))
    real = selfupdate._being_stopped
    selfupdate._being_stopped = lambda: False
    try:
        selfupdate._not_confirmed(ctx, 30, reply_to)
    finally:
        selfupdate._being_stopped = real
    return told, private


from notifier import DISCORD_CHANNELS  # noqa: E402
_told, _private = say_everywhere({"discord_user": "42"})
_text = EN("selfupdate_not_confirmed", seconds="30")
checks["'not confirmed' after a private request: the asker hears it"] = (
    _private == [_text])
checks["…and the Discord channels are left out of the announcement"] = (
    len(_told) == 1 and _told[0][0] == _text
    and set(_told[0][1]) == set(DISCORD_CHANNELS))
_told, _private = say_everywhere(None)
checks["…other way: nobody asked in private: every channel, and no "
       "private copy"] = (
    _private == [] and len(_told) == 1 and _told[0][1] == ())

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
