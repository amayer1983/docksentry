#!/usr/bin/env python3
"""The rollback never removes the only copy of a container (F7).

A flapping link: single calls time out, the ones around them answer.
Measured on 69db614 with a stand-in daemon and the real
`_update_standalone`: `rename web web_old` and `inspect web_old` ran
into the timeout without reaching the daemon, everything else
answered. The rollback took the unanswered inspect for "the backup is
there" (`_container_exists` says yes when in doubt), sent `rm -f web`,
and the user's only `web` was gone; the next start said that neither
the container nor its backup is there any more.

The rollback asks in three states now — there, not there, no answer —
and removes and renames only when `<name>_old` is known to be there
and known to be this run's backup: a `web_old` an earlier run left is
never promoted to `web`. With no answer nothing is touched, the note
stays for the next start, and the message says what is known.

The matrix: which call runs into the timeout {the rename, the inspect
of `web_old`, the remove, the rename back, the start} — each lost on
the way or answered and the answer lost — × what made the update roll
back {its own rename timed out, not received / received; the new
container failed its health check} × an older `web_old` there before
the update {no, yes}. In each cell:

  * a copy of the original container exists at the end, after the
    update and after the next start;
  * the update message fits what is there: "rolled back" only where the
    original runs under its name again, and where it does not, the
    message says where it is;
  * the next start keeps what the message promised, never removes the
    original, and never leaves it stopped without a word.

Then the restore branch of the start: "restored and started" only where
the start answered.

What is real: `_update_standalone` with its real rollback, rename
helper, stop, journal and kept notes; `recovery` at the next start; the
language files. Stood in: the daemon (a dict of containers with their
Ids) and the parts of the update that read images.

Exits non-zero on any failure.
"""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, "..", "app")
sys.path.insert(0, APP)

import recovery                                             # noqa: E402
import selfupdate                                           # noqa: E402
import update_checker                                       # noqa: E402
import weekly_report                                        # noqa: E402
from i18n import get_translator                             # noqa: E402
from update_checker import UpdateChecker                    # noqa: E402

checks = {}
en = get_translator("en")
# The start's "stays up" watch of a finished swap (F12) without the
# real thirty seconds; an older tree has neither.
recovery.SLEEP = lambda s: None
STAY = getattr(selfupdate, "STAY_FORMAT", None)


def check(label, ok, why=""):
    checks[label] = bool(ok)
    if not ok and why:
        print(f"      → {label}: {why}")


def R(rc=0, out="", err=""):
    return types.SimpleNamespace(returncode=rc, stdout=out, stderr=err)


ORIG, STALE, NEW = "id-web-original", "id-web-earlier", "id-web-new"
# What ssh says when the link is refused before the call reaches the host.
LINK_SSH = "ssh: connect to host nas port 22: Connection refused"
# What ssh says when the link drops in the middle of a call.
DROP = "Connection to nas closed by remote host."


def dropped(tail=DROP, verb="kill", target="web"):
    """(rc, stderr) of a call over `ssh://nas` whose link failed, as the
    real CLI gives it. Measured on 03.12.2026 with the Docker CLI 29.5.3:
    a refused ssh port and a link dropped in the middle of a call (a
    stand-in `ssh` on PATH that bridges `docker system dial-stdio` and
    exits 255) both exit 1, never 255, with ssh's exit and its stderr
    wrapped into the text."""
    return (1, f'error during connect: Post "http://docker.example.com/'
               f'v1.54/containers/{target}/{verb}": command [ssh -o '
               f'ConnectTimeout=30 -T -- nas docker system dial-stdio] has '
               f'exited with exit status 255, make sure the URL is valid, '
               f'and Docker 18.09 or later is installed on the remote host: '
               f'stderr={tail}')


# The same for `podman --url ssh://…` (Podman 4.9.3, measured the same
# day): exit 125.
PODMAN_DROPPED = (
    125, "Cannot connect to Podman. Please verify your connection to the "
    "Linux system using `podman system connection list`, or try `podman "
    "machine init` and `podman machine start` to manage a new Linux VM\n"
    "Error: unable to connect to Podman socket: failed to connect: dial "
    "tcp 10.0.0.2:22: connect: connection refused: "
    "ssh://root@nas/run/podman/podman.sock")


class Flaky:
    """nas over a flapping link. `cuts` maps a call — (verb, target) —
    to how it times out, once: "lost" (it never reached the daemon) or
    "reply" (the daemon did it, the answer was lost). Every other call
    answers. `refuse` holds calls the daemon refuses once (rc 1);
    `refuse_err` maps a call to the (rc, stderr) its refusal comes back
    with instead, such as a link that failed fast. `after` maps a call to
    cuts that only start once it has been made."""
    name = "nas"

    def __init__(self, cuts=None, stale=False, refuse=(), refuse_err=None,
                 after=None):
        self.cuts = dict(cuts or {})
        self.after = {k: dict(v) for k, v in (after or {}).items()}
        self.refuse = set(refuse)
        self.refuse_err = dict(refuse_err or {})
        self.state = {"web": ["running", ORIG]}
        if stale:
            self.state["web_old"] = ["exited", STALE]
        self.calls = []

    def _do(self, verb, target, act):
        self.calls.append((verb, target))
        how = self.cuts.pop((verb, target), None)
        self.cuts.update(self.after.pop((verb, target), {}))
        if how == "lost":
            raise subprocess.TimeoutExpired(
                ["docker", "-H", "ssh://nas", verb, target], 30)
        if how == "reply255":
            # It went through and the link dropped before the answer:
            # ssh exits 255, and the CLI exits 1 with that in its text
            # instead of raising a timeout (`dropped`).
            act()
            return R(*dropped(verb=verb, target=target))
        if (verb, target) in self.refuse:
            self.refuse.discard((verb, target))
            rc, err = self.refuse_err.get(
                (verb, target), (1, f"Error: could not {verb} {target}"))
            return R(rc, "", err)
        r = act()
        if how == "reply":
            raise subprocess.TimeoutExpired(
                ["docker", "-H", "ssh://nas", verb, target], 30)
        return r

    def _set(self, n, s):
        if n not in self.state:
            return R(1, "", f"Error: No such container: {n}")
        self.state[n][0] = s
        return R()

    def stop(self, n, **k):
        return self._do("stop", n, lambda: self._set(n, "exited"))

    def kill(self, n, **k):
        def act():
            # A daemon refuses to kill what does not run, in its own
            # words (Docker 29.5.3, measured 03.12.2026).
            if n in self.state and self.state[n][0] != "running":
                return R(1, "", f"Error response from daemon: cannot kill "
                         f"container: {n}: container {self.state[n][1]} "
                         f"is not running")
            return self._set(n, "exited")
        return self._do("kill", n, act)

    def start(self, n, **k):
        return self._do("start", n, lambda: self._set(n, "running"))

    def pull(self, *a, **k):
        return self._do("pull", "", lambda: R())

    def ps(self, **k):
        return self._do("ps", "", lambda: R(
            0, "\n".join(sorted(self.state)) + "\n"))

    def rm(self, n, **k):
        def act():
            self.state.pop(n, None)
            return R()
        return self._do("rm", n, act)

    def rename(self, src, dst, **k):
        def act():
            if src not in self.state or dst in self.state:
                return R(1, "", "Error: name in use or missing")
            self.state[dst] = self.state.pop(src)
            return R()
        return self._do("rename", src, act)

    def run(self, args, timeout=None):
        verb = args[0] if args else "?"
        target = args[-1] if args else ""
        if verb == "run":
            def act():
                self.state[target] = ["running", NEW]
                return R()
            return self._do("run", target, act)
        if verb == "start":
            return self.start(target)
        if verb == "inspect" and "--format" in args:
            fmt = args[args.index("--format") + 1]

            def act():
                if target not in self.state:
                    return R(1, "", f"Error: No such object: {target}")
                s, cid = self.state[target]
                if fmt == "{{.State.Running}}":
                    # Docker says true for a container in its restart
                    # loop as well.
                    return R(0, "true\n" if s in (
                        "running", "restarting", "looping", "sick")
                        else "false\n")
                if fmt == "{{.State.Status}}":
                    # One look at a loop or a sick one: it runs.
                    return R(0, ("running" if s in ("looping", "sick")
                                 else s) + "\n")
                if STAY and fmt == STAY:
                    return R(0, self.stay(s) + "\n")
                if fmt == "{{.State.ExitCode}}":
                    return R(0, "0\n")
                if fmt == "{{.Id}}":
                    return R(0, cid + "\n")
                return R(0, "\n")
            return self._do("inspect", target, act)
        if verb == "inspect":
            def act():
                if target not in self.state:
                    return R(1, "", f"Error: No such object: {target}")
                s, cid = self.state[target]
                return R(0, json.dumps([{
                    "Id": cid, "Name": f"/{target}",
                    "State": {"Running": s == "running"},
                    "Config": {"Image": "nginx:1.25", "Env": [],
                               "Labels": {}},
                    "HostConfig": {"RestartPolicy": {"Name": "no"},
                                   "Binds": [], "PortBindings": {}},
                    "Mounts": []}]))
            return self._do("inspect-json", target, act)
        return self._do(verb, target, lambda: R())

    looks = 0

    def stay(self, s):
        """`selfupdate.STAY_FORMAT` for a container in state `s`.
        "looping" is a restart loop as the daemons show it (measured on
        03.12.2026, Docker 29.5.3 and Podman 4.9.3): `running` at most
        looks, with a new RestartCount and StartedAt after each crash —
        here at every look. "sick" runs with an `unhealthy` healthcheck."""
        self.looks += 1
        if s == "looping":
            return (f"running {self.looks} "
                    f"2026-12-03T00:00:{self.looks:02d}.5Z none")
        if s == "sick":
            return "running 0 2026-12-03T00:00:00Z unhealthy"
        return f"{s} 0 2026-12-03T00:00:00Z none"

    # What is there, by Id.
    def where(self, cid):
        return [n for n, (s, i) in self.state.items() if i == cid]

    def runs(self, cid):
        return [n for n, (s, i) in self.state.items()
                if i == cid and s == "running"]


def notes(data):
    return sorted(f for f in os.listdir(data) if f.startswith(
        "update_inflight"))


def update_on(d, data, health="healthy", history=None, patch=None):
    """The real `_update_standalone` of `web` on `d`, notes under
    `data`; `health` is what the new container's health check says.
    `history` collects what `_save_history` was handed; `patch(c)`
    changes the checker before it runs."""
    c = UpdateChecker.__new__(UpdateChecker)
    c.config = types.SimpleNamespace(
        docker_stop_timeout=10, container_cli="docker", debug=False,
        inflight_file=os.path.join(data, "update_inflight.json"))
    c._backend = d
    for n in ("_debug", "_trace", "_save_history",
              "_attach_extra_networks"):
        setattr(c, n, lambda *a, **k: None)
    if history is not None:
        c._save_history = lambda *a, **k: history.append(a)
    c._lifecycle_timeout = lambda: 30
    c._get_image_defaults = lambda img: {}
    c._image_config = lambda img: {}
    c._cgroup_version = lambda backend: 2
    c._build_run_args = lambda *a, **k: ["docker", "run", "-d", "web"]
    c._before_ref = lambda n, i: i
    c._layer_farewell = lambda n: ""
    c._tail_logs = lambda n, lines=10: ""
    c._health_output = lambda n: ""
    c._verify_running_image = lambda n, i: (
        health != "mismatch", "`web` is still running the old image")
    c._wait_healthy = lambda name, **kw: (health, "running", health)
    c._format_version_arrow = lambda a, b: ""
    c._audit_inspect_coverage = lambda config: None
    if patch is not None:
        patch(c)
    sleep = update_checker.time.sleep
    update_checker.time.sleep = lambda s: None
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            return c._update_standalone("web", "nginx:1.26")
    except Exception as e:                          # noqa: BLE001
        return None, f"raised {type(e).__name__}: {e}"
    finally:
        update_checker.time.sleep = sleep


def start_on(d, data):
    cfg = types.SimpleNamespace(
        inflight_file=os.path.join(data, "update_inflight.json"))
    with contextlib.redirect_stdout(io.StringIO()):
        return recovery.recover_interrupted_updates(
            cfg, [types.SimpleNamespace(name="nas", backend=d)], en)


# Only if the host answers by then: a start that finds it still deaf
# keeps the note, and after a day the note starts nothing (B17).
PROMISE = ("a restart of Docksentry within a day looks again if the host "
           "answers by then")


def claim(msg):
    """What the update message says about the original container, as a
    test on the daemon `d`, or None when it says nothing about it."""
    if "stopped under its name" in msg:
        return "under `web`, stopped", (
            lambda d: d.where(ORIG) == ["web"] and not d.runs(ORIG))
    if "did not start again" in msg:
        return "put back as `web`, not running", (
            lambda d: d.where(ORIG) == ["web"] and not d.runs(ORIG))
    if "did not answer its start" in msg:
        return "put back as `web`", (lambda d: d.where(ORIG) == ["web"])
    if "nothing was removed or renamed" in msg:
        # Not rolled back after a rename that was confirmed: the
        # original is the backup.
        return "stopped as `web_old`", (
            lambda d: d.where(ORIG) == ["web_old"] and not d.runs(ORIG))
    if ("stopped, as `web` or as `web_old`" in msg
            or "could not be put back" in msg
            or "renamed to `web_old`, so it may be stopped" in msg):
        return "stopped, as `web` or `web_old`", (
            lambda d: d.where(ORIG) in (["web"], ["web_old"])
            and not d.runs(ORIG))
    if msg.endswith("was not renamed and runs again"):
        # The rename refused, `web` started again under its name; an
        # older `web_old` may stay beside it.
        return "running as `web`, not renamed", (
            lambda d: d.runs(ORIG) == ["web"])
    if msg.endswith("— rolled back") or " — " not in msg:
        # "rolled back", or an error that says nothing more: the
        # original must be running under its name again.
        return "running as `web`", (
            lambda d: d.runs(ORIG) == ["web"] and "web_old" not in d.state)
    return None, None


# What each thing the start can say claims about the original afterwards,
# as a test on the cell. "Says something" was enough before: a start
# that said "neither the container nor its backup is there any more"
# beside a stopped `web_old` kept the promise (review of 616c382).
def _both(c):
    return c["then_where"] == ["web_old"] and "web" in c["then_names"]


TOLD = {
    "recovery_kept_started": lambda c: c["then_runs"] == ["web"],
    "recovery_restored": lambda c: c["then_runs"] == ["web"],
    "recovery_kept_stopped": lambda c: (c["then_where"] == ["web"]
                                        and not c["then_runs"]),
    "recovery_restored_not_started": lambda c: (c["then_where"] == ["web"]
                                                and not c["then_runs"]),
    "recovery_kept_start_unanswered": lambda c: c["then_where"] == ["web"],
    "recovery_restored_start_unanswered": (
        lambda c: c["then_where"] == ["web"]),
    "recovery_kept_both": _both,
    "recovery_rollback_unfinished": _both,
    "recovery_failed": lambda c: c["then_where"] == ["web_old"],
    "recovery_restore_unanswered": (
        lambda c: c["then_where"] in (["web"], ["web_old"])),
    "recovery_stale": lambda c: c["then_where"] == ["web_old"],
    "recovery_kept_running_beside": _both,
    "recovery_gone": lambda c: not c["then_where"],
}


def told(c):
    """The key the start said in cell `c` and whether the state after it
    is what that says; ("", True) when it said nothing."""
    if not c["said"]:
        return "", True
    for key, fits in TOLD.items():
        if c["said"] == en(key, name="web @nas", old="web_old"):
            return key, fits(c)
    return "?", False


def cell(cuts, stale=False, health="healthy", refuse=(), refuse_err=None,
         after=None):
    data = tempfile.mkdtemp(prefix="f7-cell-")
    try:
        d = Flaky(cuts, stale=stale, refuse=refuse, refuse_err=refuse_err,
                  after=after)
        ok, msg = update_on(d, data, health=health)
        msg = str(msg)
        out = {"ok": ok, "msg": msg, "kept": bool(notes(data)),
               "where": d.where(ORIG), "runs": d.runs(ORIG),
               "names": sorted(d.state), "stale": d.where(STALE),
               "calls": list(d.calls)}
        what, fits = claim(msg)
        out["claim"] = what
        out["fits"] = bool(fits and fits(d))
        d.cuts.clear()
        d.after.clear()
        d.refuse.clear()
        out["said"] = start_on(d, data)
        out["then_where"] = d.where(ORIG)
        out["then_runs"] = d.runs(ORIG)
        out["then_names"] = sorted(d.state)
        out["then_stale"] = d.where(STALE)
        out["left"] = bool(notes(data))
        return out
    finally:
        shutil.rmtree(data, ignore_errors=True)


# ── 1. The probe, as measured ───────────────────────────────────────────
_c = cell({("rename", "web"): "lost", ("inspect", "web_old"): "lost"})
check("the flap probe: the rename and the inspect of `web_old` time out "
      "— `web` is not removed",
      _c["where"] == ["web"],
      f"names {_c['names']}, msg {_c['msg']!r}")
check("…the note stays and the next start brings it back",
      _c["kept"] and _c["then_runs"] == ["web"]
      and _c["said"] == en("recovery_kept_started", name="web @nas"),
      f"kept {_c['kept']}, said {_c['said']!r}, runs {_c['then_runs']}")

# ── 2. The matrix ───────────────────────────────────────────────────────
CALLS = [
    ("the rename", ("rename", "web")),
    ("the inspect of `web_old`", ("inspect", "web_old")),
    ("the remove", ("rm", "web")),
    ("the rename back", ("rename", "web_old")),
    ("the start", ("start", "web")),
]
TRIGGERS = [
    # (label, cuts that make the update roll back, health)
    ("its rename timed out, not received", {("rename", "web"): "lost"},
     "healthy"),
    ("its rename timed out, received", {("rename", "web"): "reply"},
     "healthy"),
    ("the new container failed its health check", {}, "unhealthy"),
    ("the daemon refused the new container", {}, "refused"),
    ("the new container runs the old image", {}, "mismatch"),
]
# The reasons that are the new container's, not the link's.
FAILED = ("the new container failed its health check",
          "the daemon refused the new container",
          "the new container runs the old image")
_rows = []
# Cells where the rename back or the start went through and its answer
# came back as an ssh exit 255: (label, call, cell).
_fast = []
# Cells where the rollback's start timed out without reaching the daemon.
_lost_start = []
for call_label, call in CALLS:
    # The start also refused outright: "rolled back" was said whatever
    # the start answered. "reply255": the rename back or the start went
    # through and the link dropped before the answer, so ssh exits 255
    # (F7 Nachtrag). Read as the daemon's refusal, the message said `web`
    # was left stopped as `web_old`, or did not start, while it was back
    # and running (review of 303e4ee, measured with this stand-in).
    hows = {("start", "web"): ("lost", "reply", "refused", "reply255"),
            ("rename", "web_old"): ("lost", "reply", "reply255"),
            }.get(call, ("lost", "reply"))
    for how in hows:
        triggers = (TRIGGERS if call != ("rename", "web")
                    else [("it timed out", {}, "healthy")])
        for trig_label, trig_cuts, health in triggers:
            for stale in (False, True):
                cuts = dict(trig_cuts)
                if how != "refused":
                    cuts[call] = how
                # An older `web_old` survives to the rollback only where
                # the daemon refused to clear it; then a rename of `web`
                # onto it is refused as well, and only a rename that
                # timed out still reaches the rollback.
                refuse = set()
                if stale and ("rename", "web") in cuts:
                    refuse.add(("rm", "web_old"))
                if health == "refused":
                    refuse.add(("run", "web"))
                if how == "refused":
                    refuse.add(call)
                label = (f"{call_label} {how}, rollback because "
                         f"{trig_label}, older `web_old` "
                         f"{'there' if stale else 'not there'}")
                _c = cell(cuts, stale=stale, health=health, refuse=refuse)
                _rows.append((label, _c))
                if how in ("reply255", "reply") and call in (
                        ("start", "web"), ("rename", "web_old")):
                    _fast.append((label, call, _c))
                if how == "lost" and call == ("start", "web"):
                    _lost_start.append((label, _c))

for label, call, c in _fast:
    if call not in c["calls"]:
        continue                # the rollback never got that far
    # A timed-out answer too: the rollback looks once, and "it runs"
    # settles it.
    check(f"{label}: it went through, so the original runs as `web` and "
          f"the message says so",
          c["runs"] == ["web"] and c["claim"] == "running as `web`",
          f"original under {c['where']} running {c['runs']}, claims "
          f"{c['claim']!r}, msg {c['msg']!r}")

# A start that timed out and did not happen: right after it `web` is not
# running, but Docker carries on after we stop waiting, so that look does
# not settle it. Said as not known, and the next start starts it.
for label, c in _lost_start:
    if ("start", "web") not in c["calls"]:
        continue
    check(f"{label}: said as a start without an answer, and the next start "
          f"brings the original back",
          "did not answer its start" in c["msg"]
          and c["then_runs"] == ["web"],
          f"msg {c['msg']!r}, said {c['said']!r}, runs {c['then_runs']}")

# The same calls with an ssh exit 255 where the look after it gets no
# answer either, and a start refused by the link before it reached the
# daemon: said as what is known.
for label, cuts, after, refuse, refuse_err, want in (
        ("the rename back went through, its answer an ssh exit 255, and "
         "the look after it lost", {("rename", "web_old"): "reply255"},
         {("rename", "web_old"): {("inspect", "web"): "lost"}},
         set(), None, "did not say whether `web_old` was put back"),
        ("the start went through, its answer an ssh exit 255, and the "
         "look after it lost", {("start", "web"): "reply255"},
         {("start", "web"): {("inspect", "web"): "lost"}},
         set(), None, "did not answer its start"),
        ("the start refused by the link (ssh exit 255) before it reached "
         "the daemon", {}, None, {("start", "web")},
         {("start", "web"): dropped(LINK_SSH, "start")},
         "did not start again")):
    _c = cell(cuts, health="unhealthy", refuse=refuse,
              refuse_err=refuse_err, after=after)
    _rows.append((f"{label}, rollback because the new container failed "
                  f"its health check", _c))
    check(f"{label}: the message says {want!r}",
          want in _c["msg"], f"msg {_c['msg']!r}")

# ── 2c. A refusal that is not the daemon's answer ──────────────────────
# A link that fails fast instead of timing out comes back with a non-zero
# exit and the link's own words. `_probe_id` took every refused inspect
# for "not there". Measured on 616c382 with this stand-in: a rename of
# `web` that timed out after it went through, then the inspect of
# `web_old` refused by the link — the message said `web` was stopped
# under its name (it was `web_old`), the next start said neither was
# there and dropped the note. And after a failed health check the
# rollback said there was no `web_old`, and the next start removed it
# (the original) as a finished swap's leftover. Only "no such container"
# / "no such object" says the container is not there (`hostcheck._gone`).
LINK = [
    ("error during connect", 1,
     'error during connect: Get "http://docker.example/v1.45/containers/'
     'web_old/json": dial tcp 10.0.0.2:2375: connect: connection refused'),
    ("ssh exit 255 inside the Docker CLI's exit 1", 1,
     dropped(LINK_SSH, "json", "web_old")[1]),
    ("Cannot connect", 1,
     "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
     "Is the docker daemon running?"),
    ("Podman's exit 125", 125, PODMAN_DROPPED[1]),
]
_refusal_rows = []
for kind, rc, err in LINK:
    for trig_label, trig_cuts, health in (
            [("its rename timed out, not received",
              {("rename", "web"): "lost"}, "healthy"),
             ("its rename timed out, received",
              {("rename", "web"): "reply"}, "healthy")] + TRIGGERS[2:]):
        for stale in (False, True):
            refuse = {("inspect", "web_old")}
            if stale and ("rename", "web") in trig_cuts:
                refuse.add(("rm", "web_old"))
            if health == "refused":
                refuse.add(("run", "web"))
            label = (f"the inspect of `web_old` refused by the link "
                     f"({kind}), rollback because {trig_label}, older "
                     f"`web_old` {'there' if stale else 'not there'}")
            _c = cell(dict(trig_cuts), stale=stale, health=health,
                      refuse=refuse,
                      refuse_err={("inspect", "web_old"): (rc, err)})
            _rows.append((label, _c))
            _refusal_rows.append((label, _c))

for label, c in _refusal_rows:
    check(f"{label}: nothing is removed or renamed after it",
          not [k for k in c["calls"][c["calls"].index(
              ("inspect", "web_old")) + 1:]
               if k[0] in ("rm", "rename")],
          f"calls {c['calls']}")

# The rename of `web` refused (F7 review): by the daemon, because an
# older `web_old` it would not clear holds the name; by the link; or
# done and its answer lost to an ssh exit 255. The update stopped there
# with "Couldn't back up", and the host's journal stayed: the next start
# took `web` beside `web_old` for a finished swap and removed `web_old`
# without a word, `web` still stopped (measured on 69db614 and 616c382).
for label, stale, refuse, refuse_err, cuts in (
        ("the rename refused by the daemon, an older `web_old` there", True,
         {("rm", "web_old")}, None, {}),
        ("the rename refused by the link (error during connect), an "
         "older `web_old` there", True, {("rm", "web_old"),
                                         ("rename", "web")},
         {("rename", "web"): (1, LINK[0][2])}, {}),
        ("the rename refused by the link (ssh exit 255)", False,
         {("rename", "web")}, {("rename", "web"): (1, LINK[1][2])}, {}),
        ("the rename refused by the daemon, an older `web_old` there, "
         "the start of `web` refused", True,
         {("rm", "web_old"), ("start", "web")}, None, {}),
        ("the rename refused by the daemon, an older `web_old` there, "
         "the start of `web` lost", True, {("rm", "web_old")}, None,
         {("start", "web"): "lost"}),
        ("the rename refused by the daemon, an older `web_old` there, "
         "the start of `web` answered and the answer lost", True,
         {("rm", "web_old")}, None, {("start", "web"): "reply"}),
        ("the rename went through, its answer an ssh exit 255", False,
         set(), None, {("rename", "web"): "reply255"}),
        ("the rename went through, its answer an ssh exit 255, the "
         "inspect of `web` refused by the link", False,
         {("inspect", "web")}, {("inspect", "web"): (1, LINK[1][2])},
         {("rename", "web"): "reply255"})):
    _c = cell(cuts, stale=stale, refuse=refuse, refuse_err=refuse_err)
    _rows.append((label, _c))
    if "the start" not in label and "went through" not in label:
        check(f"{label}: the rename did not happen, `web` runs again and "
              f"the next start has nothing to say",
              _c["runs"] == ["web"] and not _c["kept"] and not _c["said"]
              and "was not renamed and runs again" in _c["msg"],
              f"runs {_c['runs']}, kept {_c['kept']}, said {_c['said']!r}, "
              f"msg {_c['msg']!r}")
    if stale:
        check(f"{label}: the older `web_old` is left where it is",
              _c["then_stale"] == ["web_old"],
              f"older one after the start under {_c['then_stale']}, "
              f"said {_c['said']!r}")

# An earlier, cut-off update kept a note for `web`; this one finds the
# rename refused and starts `web` again. `web` runs under its name, so
# the old note has nothing left to promise: a `web` the user stops
# afterwards stays stopped at the next start (`_drop_kept`, as at every
# other end with `web` running).
data = tempfile.mkdtemp(prefix="f7-dropkept-")
try:
    _cfg = types.SimpleNamespace(
        inflight_file=os.path.join(data, "update_inflight.json"))
    with open(recovery.kept_path(_cfg, "nas", "web"), "w",
              encoding="utf-8") as f:
        json.dump({"name": "web", "old_name": "web_old", "host": "nas",
                   "ran": True, "rename_sent": False, "id": ORIG,
                   "ts": __import__("time").time()}, f)
    d = Flaky(stale=True, refuse={("rm", "web_old")})
    _ok, _msg = update_on(d, data)
    _left = notes(data)
    d.state["web"][0] = "exited"            # the user stops it
    _said = start_on(d, data)
    check("the rename refused, `web` started again: an earlier kept note "
          "goes, and a `web` stopped afterwards stays stopped",
          d.runs(ORIG) == [] and not _said and not _left,
          f"msg {_msg!r}, notes after the update {_left}, said {_said!r}, "
          f"runs {d.runs(ORIG)}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# `docker run` creates the container before it starts it, and a start
# that fails (a port in use) leaves it there, created, with the run's
# exit non-zero. The rollback after it with no answer about `web_old`:
# the start finds the new `web` beside the original `web_old`.
class Created(Flaky):
    def run(self, args, timeout=None):
        if args[:1] == ["run"] and ("run", args[-1]) in self.refuse:
            self.state[args[-1]] = ["created", NEW]
        return super().run(args, timeout=timeout)


for how in ("lost", "link"):
    data = tempfile.mkdtemp(prefix="f7-created-")
    try:
        d = Created({("inspect", "web_old"): "lost"} if how == "lost"
                    else {},
                    refuse={("run", "web")} | ({("inspect", "web_old")}
                                               if how == "link" else set()),
                    refuse_err={("inspect", "web_old"): (1, LINK[1][2])})
        _ok, _msg = update_on(d, data)
        d.cuts.clear()
        d.refuse.clear()
        _said = start_on(d, data)
        check(f"the new container created and its start refused, the "
              f"inspect of `web_old` {how}: the next start says the update "
              f"failed and its rollback did not finish, both stay",
              _said == en("recovery_rollback_unfinished", name="web @nas",
                          old="web_old")
              and d.where(ORIG) == ["web_old"] and "web" in d.state,
              f"msg {_msg!r}, said {_said!r}, names {sorted(d.state)}")
    finally:
        shutil.rmtree(data, ignore_errors=True)

# `_probe_id` itself, against what the two engines say.
for err, rc, want in (
        ("Error: No such object: web_old", 1, ""),
        ("Error response from daemon: No such container: web_old", 1, ""),
        ('Error: no such container "web_old"', 125, ""),
        ("Error: inspecting object: no such container web_old", 125, ""),
        (LINK[0][2], 1, None), (LINK[1][2], 1, None),
        (LINK[2][2], 1, None), (LINK[3][2], 125, None),
        ("permission denied while trying to connect to the Docker daemon "
         "socket", 1, None)):
    _p = UpdateChecker.__new__(UpdateChecker)
    _p._backend = types.SimpleNamespace(
        run=lambda *a, _rc=rc, _e=err, **k: R(_rc, "", _e))
    _p._lifecycle_timeout = lambda: 30
    if not hasattr(_p, "_probe_id"):
        # Before F7 there is no `_probe_id`: red, not a traceback.
        check("`_probe_id` exists", False, "no `_probe_id` on UpdateChecker")
        break
    _got = _p._probe_id("web_old")
    check(f"`_probe_id` on rc {rc} {err[:48]!r}: "
          f"{'not there' if want == '' else 'no answer'}",
          _got == want, f"got {_got!r}")

for label, c in _rows:
    check(f"{label}: a copy of the original is there after the update "
          f"and after the next start",
          c["where"] and c["then_where"],
          f"after update {c['names']}, after start {c['then_names']}, "
          f"msg {c['msg']!r}")
    check(f"{label}: the message fits what is there",
          c["claim"] is not None and c["fits"],
          f"claims {c['claim']!r}, original under {c['where']} running "
          f"{c['runs']}, names {c['names']}, msg {c['msg']!r}")
    check(f"{label}: an older `web_old` is never put in `web`'s place, "
          f"by the update or by the next start",
          "web" not in c["stale"] and "web" not in c["then_stale"],
          f"older one under {c['stale']}, after start {c['then_stale']}")
    if "inspect of `web_old`" in label:
        _after = c["calls"][c["calls"].index(("inspect", "web_old")) + 1:]
        check(f"{label}: with no answer whether `web_old` is there, "
              f"nothing is removed or renamed",
              ("rm", "web") not in _after
              and ("rename", "web_old") not in _after,
              f"calls after the inspect {_after}")
    promised = PROMISE in c["msg"]
    check(f"{label}: a restart's look is promised only if the host answers "
          f"by then",
          "looks again" not in c["msg"] or promised, f"msg {c['msg']!r}")
    _key, _fits = told(c)
    check(f"{label}: the next start keeps what the message promised",
          (not promised or (c["kept"] and (c["said"]
                                           or c["then_runs"] == ["web"])))
          and _fits
          and (promised or c["claim"] != "running as `web`"
               or (c["said"] == "" and c["then_runs"] == ["web"]))
          and not c["left"],
          f"promised {promised}, kept {c['kept']}, said {c['said']!r} "
          f"({_key}, fits {_fits}), original then under "
          f"{c['then_where']}, runs {c['then_runs']}, note left "
          f"{c['left']}")
    if c["stale"] == ["web_old"] and c["where"] == ["web"] \
            and not c["runs"] and promised:
        check(f"{label}: the original stopped beside an older `web_old` — "
              f"the next start starts the original and leaves the older "
              f"one",
              c["said"] == en("recovery_kept_started", name="web @nas")
              and c["then_runs"] == ["web"]
              and c["then_stale"] == ["web_old"],
              f"said {c['said']!r}, runs {c['then_runs']}, older one "
              f"{c['then_stale']}")
    if (any(f"because {t}" in label for t in FAILED)
            and c["then_names"] == ["web", "web_old"]
            and c["then_where"] == ["web_old"]):
        # The new container failed and the rollback did not finish: the
        # start said "cut off when its host stopped answering … the new
        # one may never have started" (review of 616c382).
        check(f"{label}: the next start says the update failed and its "
              f"rollback did not finish",
              c["said"] == en("recovery_rollback_unfinished",
                              name="web @nas", old="web_old"),
              f"said {c['said']!r}")
    check(f"{label}: where the original ends stopped, something said so",
          c["then_runs"] == ["web"] or c["said"]
          or (c["claim"] or "").endswith("stopped")
          or "did not start again" in c["msg"],
          f"said {c['said']!r}, runs {c['then_runs']}, msg {c['msg']!r}")

# The weekly report's "↩️ N rolled back" counts what the messages say.
# It took every detail with "rolled back" in it, so "— not rolled back:
# …" and "— rolled back, but `web` did not start again" counted as
# rollbacks (review of b6a5aed). Counted: a failure whose message says
# the original runs under its name again, in the message's own words.
def weekly_counts(details):
    data = tempfile.mkdtemp(prefix="f7-weekly-")
    try:
        hist = os.path.join(data, "update_history.json")
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(hist, "w", encoding="utf-8") as f:
            json.dump([{"timestamp": now, "container": "web",
                        "image": "nginx:1.26", "success": False,
                        "detail": t} for t in details], f)
        return weekly_report.collect_stats(types.SimpleNamespace(
            history_file=hist, data_dir=data))["rolled_back"]
    finally:
        shutil.rmtree(data, ignore_errors=True)


_off = []
for label, c in _rows:
    if c["ok"]:
        continue
    _want = int(c["claim"] == "running as `web`"
                and "rolled back" in c["msg"])
    _got = weekly_counts([c["msg"]])
    if _got != _want:
        _off.append(f"{label}: counted {_got}, msg {c['msg']!r}")
check("the weekly report counts a failed update as rolled back exactly "
      "where its message says the original runs again",
      not _off, "; ".join(_off[:4]) + (f" (+{len(_off) - 4} more)"
                                       if len(_off) > 4 else ""))
for detail, want in (
        # Before F7, still in a week's history.
        ("Health check failed (running, health=unhealthy) — rolled back"
         "\nLast logs:\n```\nboom\n```", 1),
        ("Error: no such image — rolled back", 1),
        ("Recreate failed: x — rolled back, but `web` did not start "
         "again; it needs a hand", 0),
        ("Error: no such image — not rolled back: `web_old` could not be "
         "put back as `web` and is left stopped", 0),
        ("Health check failed (running, health=unhealthy) — not rolled "
         "back: the host did not say whether `web_old` is there", 0),
        ("Error: x — rolled back, but the host did not answer its start, "
         "so whether `web` runs is not known", 0)):
    check(f"weekly report: {detail[:60]!r}… counts {want}",
          weekly_counts([detail]) == want,
          f"counted {weekly_counts([detail])}")

if os.environ.get("F7_MATRIX"):
    for label, c in _rows:
        print(f"{label}\n  update: {c['msg']!r}\n  original under "
              f"{c['where']} running {c['runs']}, names {c['names']}, "
              f"kept {c['kept']}\n  start: said {c['said']!r}, original "
              f"under {c['then_where']} running {c['then_runs']}, names "
              f"{c['then_names']}, note left {c['left']}")

# ── 2b. The dependent recreate ──────────────────────────────────────────
# A `--rm` sidecar vanishes at its stop, so nothing is renamed; the clear
# of an earlier `web_old` was refused and the new container too. The
# rollback renamed the earlier one into `web`'s place and started it.
class Vanishing(Flaky):
    def stop(self, n, **k):
        r = super().stop(n, **k)
        if n == "web":
            self.state.pop("web", None)
        return r


d = Vanishing(stale=True, refuse={("rm", "web_old"), ("run", "web")})
c = UpdateChecker.__new__(UpdateChecker)
c.config = types.SimpleNamespace(docker_stop_timeout=10, debug=False)
c._backend = d
for n in ("_debug", "_trace"):
    setattr(c, n, lambda *a, **k: None)
c._lifecycle_timeout = lambda: 30
c._get_image_defaults = lambda img: {}
c._image_config = lambda img: {}
c._cgroup_version = lambda backend: 2
c._build_run_args = lambda *a, **k: ["docker", "run", "-d", "web"]
with contextlib.redirect_stdout(io.StringIO()):
    _r = c.recreate_dependent("web", "gluetun")
check("a dependent recreate that renamed nothing does not put an earlier "
      "`web_old` in `web`'s place",
      d.where(STALE) == ["web_old"] and "web" not in d.state,
      f"returned {_r!r}, names {sorted(d.state)}, earlier one under "
      f"{d.where(STALE)}")


def dependent_on(d, name="web", patch=None):
    """The real `recreate_dependent` of `name` (in gluetun's network) on
    `d`; notes under `d.data` when it has one, and none at all without
    (F9: a note that cannot be written stops the recreate, so a folder
    that is not there no longer stands for "no notes")."""
    c = UpdateChecker.__new__(UpdateChecker)
    c.config = types.SimpleNamespace(
        docker_stop_timeout=10, debug=False, container_cli="docker")
    if getattr(d, "data", ""):
        c.config.inflight_file = os.path.join(d.data, "update_inflight.json")
    c._backend = d
    for n in ("_debug", "_trace"):
        setattr(c, n, lambda *a, **k: None)
    c._lifecycle_timeout = lambda: 30
    c._get_image_defaults = lambda img: {}
    c._image_config = lambda img: {}
    c._cgroup_version = lambda backend: 2
    c._build_run_args = lambda *a, **k: ["docker", "run", "-d", name]
    # What it hands its history, on `d.history` when the caller set one.
    c._save_history = lambda *a, **k: getattr(d, "history", []).append(a)
    if patch is not None:
        patch(c)
    sleep = update_checker.time.sleep
    update_checker.time.sleep = lambda s: None
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            return c.recreate_dependent(name, "gluetun")
    except Exception as e:                          # noqa: BLE001
        return None, f"raised {type(e).__name__}: {e}"
    finally:
        update_checker.time.sleep = sleep


def kept_note(data, **rec):
    """Write a kept note for `web` on nas under `data`."""
    _cfg = types.SimpleNamespace(
        inflight_file=os.path.join(data, "update_inflight.json"))
    note = {"name": "web", "old_name": "web_old", "host": "nas",
            "ts": __import__("time").time()}
    note.update(rec)
    with open(recovery.kept_path(_cfg, "nas", "web"), "w",
              encoding="utf-8") as f:
        json.dump(note, f)


def read_kept(data):
    p = recovery.kept_path(types.SimpleNamespace(
        inflight_file=os.path.join(data, "update_inflight.json")),
        "nas", "web")
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def age_kept(data, secs):
    rec = read_kept(data)
    if rec is not None:
        rec["ts"] -= secs
        kept_note(data, **rec)


TOUCH = ("stop", "kill", "rm", "rename", "run", "start")
UNFINISHED = en("recovery_rollback_unfinished", name="web @nas",
                old="web_old")

# A later update that gets past the hold on a note: since the hold lasts
# at any age (A1), only the start's branches that read what such an
# update carried over are still reached this way, so the tests below
# switch the hold off to build that note, and the real update is shown
# held in A1.
NO_HOLD = lambda c: setattr(c, "_kept_backup",           # noqa: E731
                            lambda n, o: "")

# ── 2d. A later update and the backup an earlier one kept ───────────────
# The review of 303e4ee, measured with its probe (scratchpad
# f7rev/probes/twice.py) and the real `_update_standalone` twice: the
# first update fails its health check and gets no answer about
# `web_old`, so nothing is touched — `web_old` the original, stopped,
# `web` the broken new one, and a note for the next start. A second
# update of `web` before that start (a retry, "Update all", the scheduled
# pass) began with `rm -f web_old` and removed the original without a
# word; failing too, it said "— rolled back" to the broken new one, and
# the next start had nothing left to say. Now an update leaves a
# `<name>_old` that a kept note younger than a day points to — or where
# that cannot be told — where it is, and stops before touching anything.
for _second, _cuts, _refuse in (
        ("fails its health check too", {}, ()),
        ("would go through", {}, ()),
        ("gets no answer about `web_old` either",
         {("inspect", "web_old"): "lost"}, ()),
        ("finds the inspect of `web_old` refused by the link", {},
         {("inspect", "web_old")})):
    data = tempfile.mkdtemp(prefix="f7-twice-")
    try:
        d = Flaky({("inspect", "web_old"): "lost"})
        _ok1, _m1 = update_on(d, data, health="unhealthy")
        _first = {"where": d.where(ORIG), "new": d.runs(NEW)}
        d.cuts.clear()
        d.cuts.update(_cuts)
        d.refuse = set(_refuse)
        d.refuse_err = {("inspect", "web_old"): dropped(LINK_SSH, "start")}
        _n = len(d.calls)
        _ok2, _m2 = update_on(
            d, data, health="unhealthy" if "health" in _second else "healthy")
        _m2 = str(_m2)
        _touched = [k for k in d.calls[_n:] if k[0] in TOUCH]
        check(f"an update kept the original as `web_old`; a second one that "
              f"{_second}: the original is still there, nothing is touched",
              _first["where"] == ["web_old"] and d.where(ORIG) == ["web_old"]
              and d.runs(NEW) == ["web"] and not _touched,
              f"first left the original under {_first['where']}, now under "
              f"{d.where(ORIG)}, calls that touched something {_touched}, "
              f"msg {_m2!r}")
        check(f"…the second says it stopped and why ({_second})",
              _ok2 is False and _m2.startswith("Not updated:")
              and "`web_old`" in _m2 and "rolled back" not in _m2,
              f"ok {_ok2}, msg {_m2!r}")
        _note = read_kept(data)
        d.cuts.clear()
        d.refuse.clear()
        _said = start_on(d, data)
        check(f"…the note is still there, and the next start says the "
              f"update failed and its rollback did not finish, touching "
              f"neither ({_second})",
              _note is not None and _note.get("id") == ORIG
              and _said == UNFINISHED and d.where(ORIG) == ["web_old"]
              and d.where(NEW) == ["web"],
              f"note {_note}, said {_said!r}, names {sorted(d.state)}")
        check(f"…and the weekly report counts no rollback for it "
              f"({_second})", weekly_counts([_m2]) == 0,
              f"msg {_m2!r}")
    finally:
        shutil.rmtree(data, ignore_errors=True)

# The other way: a `web_old` no note points to is still cleared, as
# before — an older run's leftover would make the rename fail.
for label, pre, age, stale in (
        ("no kept note, an older `web_old` from some earlier run", None, 0,
         True),
        # A note that names it holds it at any age (A1, below).
        ("a kept note that names another container (cut at the stop)",
         {"id": ORIG, "ran": True, "rename_sent": False}, 0, True),
        ("a kept note without an Id that says its update sent no rename",
         {"ran": True, "rename_sent": False}, 0, True)):
    data = tempfile.mkdtemp(prefix="f7-clear-")
    try:
        if pre is not None:
            kept_note(data, **pre)
            age_kept(data, age)
        d = Flaky(stale=stale)
        _ok, _msg = update_on(d, data)
        check(f"{label}: the update clears it and goes through",
              _ok is True and d.where(STALE) == [] and d.runs(NEW) == ["web"]
              and ("rm", "web_old") in d.calls,
              f"ok {_ok}, msg {str(_msg)!r}, names {sorted(d.state)}")
    finally:
        shutil.rmtree(data, ignore_errors=True)

# A kept note without an Id (written before F7) that does not say its
# update never renamed: whether `web_old` is its backup cannot be told,
# so it stays.
data = tempfile.mkdtemp(prefix="f7-noid-")
try:
    kept_note(data, ran=True)
    d = Flaky(stale=True)
    _ok, _msg = update_on(d, data)
    check("a kept note without an Id, a `web_old` there: whether it is the "
          "kept backup cannot be told, so nothing is touched",
          _ok is False and d.where(STALE) == ["web_old"]
          and d.runs(ORIG) == ["web"]
          and not [k for k in d.calls if k[0] in TOUCH],
          f"ok {_ok}, msg {str(_msg)!r}, names {sorted(d.state)}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# Cell D of the review: an earlier kept note for `web` (with its Id), an
# older `web_old` the daemon would not clear, and this update's rename
# lost. The note it kept had no Id, so the start took the stopped
# original beside the older `web_old` for "both there, the new one may
# never have started" and left it stopped. With the Id, the start knows
# `web` is the original and starts it; the older one stays.
data = tempfile.mkdtemp(prefix="f7-celld-")
try:
    kept_note(data, ran=True, id=ORIG)
    d = Flaky({("rename", "web"): "lost"}, stale=True,
              refuse={("rm", "web_old")})
    _ok, _msg = update_on(d, data)
    _note = read_kept(data)
    d.cuts.clear()
    d.refuse.clear()
    _said = start_on(d, data)
    check("an earlier kept note, an older `web_old`, the rename lost: the "
          "note carries the Id, and the start brings the original back",
          (_note or {}).get("id") == ORIG
          and _said == en("recovery_kept_started", name="web @nas")
          and d.runs(ORIG) == ["web"] and d.where(STALE) == ["web_old"],
          f"note {_note}, said {_said!r}, names {d.state}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# The same where the link went quiet while clearing the older
# `web_old`, right after the stop: that note had no Id either.
data = tempfile.mkdtemp(prefix="f7-celld2-")
try:
    kept_note(data, ran=True, id=ORIG)
    d = Flaky({("rm", "web_old"): "lost"}, stale=True)
    _ok, _msg = update_on(d, data)
    _note = read_kept(data)
    d.cuts.clear()
    _said = start_on(d, data)
    check("an earlier kept note, an older `web_old`, the link quiet while "
          "clearing it: the note carries the Id, and the start brings the "
          "original back",
          (_note or {}).get("id") == ORIG
          and _said == en("recovery_kept_started", name="web @nas")
          and d.runs(ORIG) == ["web"] and d.where(STALE) == ["web_old"],
          f"msg {str(_msg)!r}, note {_note}, said {_said!r}, names "
          f"{d.state}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# Both names there from an earlier update (the original stopped as
# `web_old`, the new `web` created and never started), its note two
# days old, so a later update gets past it and is cut at the stop. Its
# note carries `web`'s Id, the new one's, and the start took that for
# "the rename never happened" and said `web` needs a hand without naming
# the original beside it (review of 3a7ffd0, scratchpad
# fu_rev/probes/stopcut.py, measured on 3a7ffd0 and on 303e4ee). Only the
# earlier note's Id tells `web_old` the original from an older leftover
# (cell D, above), so the later note carries it, and the start names
# both. A third update before that start holds too.
BOTH = en("recovery_kept_both", name="web @nas", old="web_old")
for how, cuts in (
        ("cut at the stop", {("stop", "web"): "lost",
                             ("kill", "web"): "lost"}),
        ("the host quiet right after the stop",
         {("rm", "web_old"): "lost"})):
    data = tempfile.mkdtemp(prefix="fu-twoday-")
    try:
        kept_note(data, ran=True, id=ORIG)
        age_kept(data, 2 * recovery.INFLIGHT_TRUST_SECONDS)
        d = Flaky()
        d.state = {"web_old": ["exited", ORIG], "web": ["exited", NEW]}
        d.cuts = dict(cuts)
        _ok, _msg = update_on(d, data, patch=NO_HOLD)
        _note = read_kept(data)
        d.cuts.clear()
        _said = start_on(d, data)
        check(f"both names there, the earlier note two days old, a later "
              f"update {how}: the note carries the original's Id, and the "
              f"start names both and touches neither",
              _ok is False and (_note or {}).get("backup_id") == ORIG
              and _said == BOTH and d.where(ORIG) == ["web_old"]
              and d.where(NEW) == ["web"] and not notes(data),
              f"ok {_ok}, msg {str(_msg)[-120:]!r}, note {_note}, said "
              f"{_said!r}, names {d.state}")
    finally:
        shutil.rmtree(data, ignore_errors=True)

data = tempfile.mkdtemp(prefix="fu-twoday-third-")
try:
    kept_note(data, ran=True, id=ORIG)
    age_kept(data, 2 * recovery.INFLIGHT_TRUST_SECONDS)
    d = Flaky()
    d.state = {"web_old": ["exited", ORIG], "web": ["exited", NEW]}
    d.cuts = {("stop", "web"): "lost", ("kill", "web"): "lost"}
    update_on(d, data, patch=NO_HOLD)
    d.cuts.clear()
    del d.calls[:]
    _ok, _msg = update_on(d, data)
    _said = start_on(d, data)
    check("…and a third update before that start leaves the original "
          "alone, says so, and the start still names both",
          _ok is False and "web_old" in str(_msg)
          and not [k for k in d.calls if k[0] in TOUCH]
          and d.where(ORIG) == ["web_old"] and _said == BOTH,
          f"ok {_ok}, msg {str(_msg)!r}, said {_said!r}, names {d.state}, "
          f"calls {[k for k in d.calls if k[0] in TOUCH]}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# Cut a third time, each note two days old when the next update comes:
# the backup's Id passes from note to note, not the Id of the `web` the
# second update started from.
data = tempfile.mkdtemp(prefix="fu-twoday-chain-")
try:
    kept_note(data, ran=True, id=ORIG)
    d = Flaky()
    d.state = {"web_old": ["exited", ORIG], "web": ["exited", NEW]}
    for _ in range(2):
        age_kept(data, 2 * recovery.INFLIGHT_TRUST_SECONDS)
        d.cuts = {("stop", "web"): "lost", ("kill", "web"): "lost"}
        update_on(d, data, patch=NO_HOLD)
    _note = read_kept(data)
    d.cuts.clear()
    _said = start_on(d, data)
    check("cut at the stop twice after an earlier update kept both, each "
          "note two days old: the note still carries the original's Id, "
          "and the start names both",
          (_note or {}).get("backup_id") == ORIG and _said == BOTH
          and d.where(ORIG) == ["web_old"] and d.where(NEW) == ["web"],
          f"note {_note}, said {_said!r}, names {d.state}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# The same, but `web` ran before the later update (started by hand, or it
# ran unhealthy): its note says `ran`, and the update message promised
# that a restart within a day looks again. 84e1219 said "both there — the
# new one may never have started" and left `web` stopped, also where the
# stop never reached the daemon and `web` still ran; 3a7ffd0 started it
# again but did not name `web_old` (review of 84e1219, scratchpad
# rv2/p/ran.py and ran_rm.py). Now `web` as `_kept_alone` has it, and
# `web_old` named beside it.
BESIDE = en("recovery_old_beside", name="web @nas", old="web_old")
for how, cuts, refuse, said in (
        ("its stop went through, the answer lost",
         {("stop", "web"): "reply", ("kill", "web"): "reply"}, (),
         en("recovery_kept_started", name="web @nas") + " " + BESIDE),
        ("the host quiet right after the stop",
         {("rm", "web_old"): "lost"}, (),
         en("recovery_kept_started", name="web @nas") + " " + BESIDE),
        ("its stop went through, the start refused",
         {("stop", "web"): "reply", ("kill", "web"): "reply"},
         {("start", "web")},
         en("recovery_kept_stopped", name="web @nas") + " " + BESIDE),
        ("its stop never reached the daemon",
         {("stop", "web"): "lost", ("kill", "web"): "lost"}, (),
         en("recovery_kept_running_beside", name="web @nas",
            old="web_old"))):
    data = tempfile.mkdtemp(prefix="fu-twoday-ran-")
    try:
        kept_note(data, ran=True, id=ORIG)
        age_kept(data, 2 * recovery.INFLIGHT_TRUST_SECONDS)
        d = Flaky()
        d.state = {"web_old": ["exited", ORIG], "web": ["running", NEW]}
        d.cuts = dict(cuts)
        _ok, _msg = update_on(d, data, patch=NO_HOLD)
        _note = read_kept(data)
        d.cuts.clear()
        d.refuse = set(refuse)
        _said = start_on(d, data)
        _up = "refused" not in how
        check(f"both names there, the earlier note two days old, `web` "
              f"running, a later update cut ({how}): the start says "
              f"{'it runs' if _up else 'it is stopped'} and names "
              f"`web_old` beside it",
              _ok is False and (_note or {}).get("ran") is True
              and _said == said and d.where(ORIG) == ["web_old"]
              and d.where(NEW) == ["web"]
              and (d.runs(NEW) == ["web"]) is _up and not notes(data),
              f"ok {_ok}, msg {str(_msg)[-120:]!r}, note {_note}, said "
              f"{_said!r}, names {d.state}")
    finally:
        shutil.rmtree(data, ignore_errors=True)

# The start of `web` there gets no answer: the note stays, said as such
# without naming `web_old` yet, and the start after that names both.
data = tempfile.mkdtemp(prefix="fu-twoday-ran-lost-")
try:
    kept_note(data, ran=True, id=ORIG)
    age_kept(data, 2 * recovery.INFLIGHT_TRUST_SECONDS)
    d = Flaky()
    d.state = {"web_old": ["exited", ORIG], "web": ["running", NEW]}
    d.cuts = {("stop", "web"): "reply", ("kill", "web"): "reply"}
    update_on(d, data, patch=NO_HOLD)
    d.cuts = {("start", "web"): "reply"}
    _said = start_on(d, data)
    _kept = bool(notes(data))
    _again = start_on(d, data)
    check("…and where the start of `web` gets no answer, the note stays, "
          "and the start after that says it runs and names `web_old`",
          _said == en("recovery_kept_start_unanswered", name="web @nas")
          and _kept and not notes(data)
          and _again == en("recovery_kept_running_beside", name="web @nas",
                           old="web_old")
          and d.runs(NEW) == ["web"] and d.where(ORIG) == ["web_old"],
          f"said {_said!r}, kept {_kept}, again {_again!r}, names "
          f"{d.state}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# `web` started by hand after a later update cut at the stop, before the
# start: "the new one may never have started" is not true of it either.
data = tempfile.mkdtemp(prefix="fu-twoday-hand-")
try:
    kept_note(data, ran=True, id=ORIG)
    age_kept(data, 2 * recovery.INFLIGHT_TRUST_SECONDS)
    d = Flaky()
    d.state = {"web_old": ["exited", ORIG], "web": ["exited", NEW]}
    d.cuts = {("stop", "web"): "lost", ("kill", "web"): "lost"}
    update_on(d, data, patch=NO_HOLD)
    _note = read_kept(data)
    d.cuts.clear()
    d.state["web"][0] = "running"
    _said = start_on(d, data)
    check("…and where `web` was started by hand before the start, the "
          "start says it runs and names `web_old` beside it",
          (_note or {}).get("ran") is not True
          and _said == en("recovery_kept_running_beside", name="web @nas",
                          old="web_old")
          and d.runs(NEW) == ["web"] and d.where(ORIG) == ["web_old"],
          f"note {_note}, said {_said!r}, names {d.state}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# A link that fails fast in `_kept_alone` (review of ad61870, scratchpad
# rvfu3 probes P1, P2, P4; measured again on ad61870 and 927a388). ssh
# exits 255 when the link drops: after a start that went through, the
# start said "it was not started again — it needs a hand" while `web`
# ran; at the inspect of `web` it read "not running", sent a start, and
# said "was left stopped … started again" to a `web` that ran all along.
# A non-zero exit there is looked at once, as in the update's rollback
# (`_start_and_look`); an inspect the link refused is no answer.
LINK_CLOSED = DROP
STARTED = en("recovery_kept_started", name="web @nas")
for how, setup, said_want in (
        ("both names there, the earlier note two days old, a later update "
         "cut at the stop, the start's answer lost to a fast-failing link",
         "beside", STARTED + " " + BESIDE),
        ("a plain cut at the stop, the start's answer lost to a "
         "fast-failing link", "plain", STARTED)):
    data = tempfile.mkdtemp(prefix="sfb-start255-")
    try:
        d = Flaky()
        if setup == "beside":
            kept_note(data, ran=True, id=ORIG)
            age_kept(data, 2 * recovery.INFLIGHT_TRUST_SECONDS)
            d.state = {"web_old": ["exited", ORIG], "web": ["running", NEW]}
        d.cuts = {("stop", "web"): "reply", ("kill", "web"): "reply"}
        update_on(d, data, patch=NO_HOLD)
        d.cuts = {("start", "web"): "reply255"}
        _said = start_on(d, data)
        _runs_now = d.runs(NEW if setup == "beside" else ORIG)
        check(f"{how}: the start looks once, says it runs, and drops the "
              f"note",
              _said == said_want and _runs_now == ["web"]
              and not notes(data),
              f"said {_said!r}, names {d.state}, notes {notes(data)}")
    finally:
        shutil.rmtree(data, ignore_errors=True)

# The start the link refused before it reached the daemon, and the look
# after it answers "not running": said as not started, as before.
data = tempfile.mkdtemp(prefix="sfb-start255-refused-")
try:
    kept_note(data, ran=True, id=ORIG, rename_sent=False)
    d = Flaky()
    d.state["web"][0] = "exited"
    d.refuse = {("start", "web")}
    d.refuse_err = {("start", "web"): dropped(LINK_SSH, "start")}
    _said = start_on(d, data)
    check("a kept note, `web` stopped, the start refused by the link and "
          "the look after it says stopped: it needs a hand, the note goes",
          _said == en("recovery_kept_stopped", name="web @nas")
          and d.where(ORIG) == ["web"] and not d.runs(ORIG)
          and not notes(data),
          f"said {_said!r}, names {d.state}, notes {notes(data)}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# The start refused by the link, and the look after it gets no answer
# either: not known, the note stays for the next start.
data = tempfile.mkdtemp(prefix="sfb-start255-quiet-")
try:
    kept_note(data, ran=True, id=ORIG, rename_sent=False)
    d = Flaky(after={("start", "web"): {("inspect", "web"): "lost"}})
    d.state["web"][0] = "exited"
    d.refuse = {("start", "web")}
    d.refuse_err = {("start", "web"): dropped(LINK_SSH, "start")}
    _said = start_on(d, data)
    _kept = bool(notes(data))
    _again = start_on(d, data)
    check("a kept note, `web` stopped, the start refused by the link and "
          "the look after it unanswered: said as not known, the note "
          "stays, and the start after that starts it",
          _said == en("recovery_kept_start_unanswered", name="web @nas")
          and _kept and _again == STARTED and d.runs(ORIG) == ["web"]
          and not notes(data),
          f"said {_said!r}, kept {_kept}, again {_again!r}, names "
          f"{d.state}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# The inspect of `web` refused by a fast-failing link: no answer, so no
# start is sent and nothing is claimed; the note stays, and the start
# after that finds `web` running and says nothing.
for state, again_want in (("running", ""), ("exited", STARTED)):
    data = tempfile.mkdtemp(prefix="sfb-inspect255-")
    try:
        kept_note(data, ran=True, id=ORIG, rename_sent=False)
        d = Flaky()
        d.state["web"][0] = state
        d.refuse = {("inspect", "web")}
        d.refuse_err = {("inspect", "web"): dropped(LINK_CLOSED, "json")}
        _said = start_on(d, data)
        _sent = ("start", "web") in d.calls
        _kept = bool(notes(data))
        _again = start_on(d, data)
        check(f"a kept note, `web` {state}, the inspect of `web` refused "
              f"by a fast-failing link: no start sent, said the host did "
              f"not answer, the note stays; the start after that "
              f"{'says nothing' if not again_want else 'starts it'}",
              _said == en("recovery_host_unreachable", name="web @nas",
                          old="web_old")
              and not _sent and _kept and _again == again_want
              and d.runs(ORIG) == ["web"] and not notes(data),
              f"said {_said!r}, start sent {_sent}, kept {_kept}, again "
              f"{_again!r}, names {d.state}")
    finally:
        shutil.rmtree(data, ignore_errors=True)

# The other way: `web` gone between the listing and the inspect, the
# daemon says so in words. That is an answer — the start is tried, and
# the note goes with "needs a hand", as before.
data = tempfile.mkdtemp(prefix="sfb-inspect-gone-")
try:
    kept_note(data, ran=True, id=ORIG, rename_sent=False)
    d = Flaky()
    # Listed, then gone: every call after the listing finds no `web`.
    d.state = {}
    d.ps = lambda **k: d._do("ps", "", lambda: R(0, "web\n"))
    _said = start_on(d, data)
    check("a kept note, `web` gone between the listing and the inspect "
          "(the daemon says no such object): the start is tried and the "
          "note goes, said as needing a hand",
          _said == en("recovery_kept_stopped", name="web @nas")
          and ("start", "web") in d.calls and not notes(data),
          f"said {_said!r}, calls {d.calls}, notes {notes(data)}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# The dependent recreate (review of 303e4ee, scratchpad
# f7rev/probes/dep.py): `docker run` created the new `web` and its start
# was refused (a port in use), and the inspect of `web_old` got no
# answer. Nothing is touched, as decided — and the message was only the
# run's error, with no note: `recover_dependent` only acts where `web` is
# gone, so nothing ever looked again, and the next recreate of the
# sidecar removed the original. The message names both, a note is kept,
# and a second recreate leaves the original alone.
data = tempfile.mkdtemp(prefix="f7-dep-")
try:
    d = Created({("inspect", "web_old"): "lost"}, refuse={("run", "web")})
    d.data = data
    _ok, _msg = dependent_on(d)
    _msg = str(_msg)
    _note = read_kept(data)
    check("a dependent: run created `web` and its start was refused, no "
          "answer about `web_old`: the message names both and says it needs "
          "a hand",
          _ok is False and "`web_old`" in _msg and "`web`" in _msg
          and "needs a hand" in _msg and d.where(ORIG) == ["web_old"],
          f"ok {_ok}, msg {_msg!r}, names {d.state}")
    check("…and promises the restart's look only if the host answers by "
          "then",
          PROMISE in _msg, f"msg {_msg!r}")
    check("…and a note is kept, with the Id of the original",
          (_note or {}).get("id") == ORIG and _note.get("failed") is True,
          f"note {_note}")
    d.cuts.clear()
    d.refuse.clear()
    _n = len(d.calls)
    _ok2, _msg2 = dependent_on(d)
    _touched = [k for k in d.calls[_n:] if k[0] in TOUCH]
    check("…a second recreate of the sidecar leaves the original alone and "
          "says so",
          _ok2 is False and d.where(ORIG) == ["web_old"] and not _touched
          and "`web_old`" in str(_msg2),
          f"ok {_ok2}, msg {_msg2!r}, touched {_touched}, names {d.state}")
    _said = start_on(d, data)
    check("…and the next start says what the message said, touching "
          "neither",
          _said == UNFINISHED and d.where(ORIG) == ["web_old"]
          and d.where(NEW) == ["web"],
          f"said {_said!r}, names {d.state}")
finally:
    shutil.rmtree(data, ignore_errors=True)
# A dependent whose rollback could not rename `web_old` back (refused):
# the message says where it is, and the note brings it back at the next
# start. It said the run's error alone.
data = tempfile.mkdtemp(prefix="f7-dep-left-")
try:
    d = Flaky(refuse={("run", "web"), ("rename", "web_old")})
    d.data = data
    _ok, _msg = dependent_on(d)
    _note = read_kept(data)
    d.refuse.clear()
    _said = start_on(d, data)
    check("a dependent whose rollback could not rename `web_old` back: the "
          "message says so, and the next start puts it back",
          _ok is False and "could not be put back" in str(_msg)
          and _note is not None
          and _said == en("recovery_restored", name="web @nas")
          and d.runs(ORIG) == ["web"],
          f"msg {_msg!r}, note {_note}, said {_said!r}, names {d.state}")
finally:
    shutil.rmtree(data, ignore_errors=True)
# The other way for the sidecar: an older `web_old` and no note — cleared
# and recreated, as before.
d = Flaky(stale=True)
_ok, _msg = dependent_on(d)
check("a dependent with an older `web_old` and no note: cleared and "
      "recreated",
      _ok is True and d.where(STALE) == [] and d.where(NEW) == ["web"],
      f"ok {_ok}, msg {_msg!r}, names {d.state}")

# ── 3. The restore branch of the start ──────────────────────────────────
# A note, only `web_old` there: the start renames it back and starts it.
# It said "restored and started" without reading the start's answer.
def restore_at_start(kept, cuts=(), refuse=(), refuse_err=None,
                     after=None):
    """The start finds a note (a kept one, or the host's journal) and
    only `web_old`; `cuts`/`refuse` on its calls. Returns what it said,
    the daemon and whether the note is still there."""
    data = tempfile.mkdtemp(prefix="f7-start-")
    try:
        cfg = types.SimpleNamespace(
            inflight_file=os.path.join(data, "update_inflight.json"))
        path = (recovery.kept_path(cfg, "nas", "web") if kept
                else recovery.inflight_path(cfg, "nas"))
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"name": "web", "old_name": "web_old",
                       "host": "nas", "ran": True,
                       "ts": __import__("time").time()}, f)
        d = Flaky(dict(cuts), refuse=refuse, refuse_err=refuse_err,
                  after=after)
        d.state = {"web_old": ["exited", ORIG]}
        said = start_on(d, data)
        left = bool(notes(data))
        d.cuts.clear()
        d.after.clear()
        d.refuse.clear()
        then = start_on(d, data)
        return said, d, left, then
    finally:
        shutil.rmtree(data, ignore_errors=True)


# The start's answer: refused by the daemon, lost, or went through with
# the answer lost to a timeout or an ssh exit 255 (F7 Nachtrag: a link
# that fails fast is no answer either, and the start then looks once).
_STARTS = (
    ("answered", {}, (), None, "recovery_restored"),
    ("refused", {}, {("start", "web")}, None,
     "recovery_restored_not_started"),
    ("lost", {("start", "web"): "lost"}, (), None,
     "recovery_restored_start_unanswered"),
    ("answered, the answer lost", {("start", "web"): "reply"}, (), None,
     "recovery_restored"),
    ("went through, its answer an ssh exit 255",
     {("start", "web"): "reply255"}, (), None, "recovery_restored"),
    ("refused by the link (ssh exit 255) before it reached the daemon",
     {}, {("start", "web")}, {("start", "web"): dropped(LINK_SSH, "start")},
     "recovery_restored_not_started"),
    ("went through, its answer an ssh exit 255, the look after it lost",
     {("start", "web"): "reply255", ("inspect", "web"): "lost"}, (), None,
     "recovery_restored_start_unanswered"))
for kept in (False, True):
    for how, cuts, refuse, refuse_err, key in _STARTS:
        said, d, _left, _then = restore_at_start(kept, cuts, refuse,
                                                 refuse_err)
        want = en(key, name="web @nas")
        check(f"the start restores `web` from a "
              f"{'kept note' if kept else 'journal'}, its start "
              f"{how}: says {key}",
              said == want and d.where(ORIG) == ["web"],
              f"said {said!r}, names {sorted(d.state)}")

# The rename back at the start. It took any non-zero exit for "could not
# be restored" and dropped the note, and a rename that timed out after it
# went through ended the same way (both measured with this stand-in on
# 303e4ee): `web` was back under its name, stopped, and nothing looked
# again. It looks once now; with no answer the note stays, and the start
# after that finds what is there.
RESTORE_OPEN = en("recovery_restore_unanswered", name="web @nas",
                  old="web_old")
for kept in (False, True):
    for how, cuts, refuse, refuse_err, key, then in (
            ("went through, its answer an ssh exit 255",
             {("rename", "web_old"): "reply255"}, (), None,
             "recovery_restored", ""),
            ("went through, its answer lost",
             {("rename", "web_old"): "reply"}, (), None,
             "recovery_restored", ""),
            ("refused by the daemon", {}, {("rename", "web_old")}, None,
             "recovery_failed", ""),
            ("lost, and the look after it too",
             {("rename", "web_old"): "lost"}, (), None,
             "recovery_restore_unanswered", "recovery_restored"),
            ("went through, its answer an ssh exit 255, the look after it "
             "lost", {("rename", "web_old"): "reply255"},
             (), None, "recovery_restore_unanswered",
             "recovery_kept_started")):
        said, d, left, _then = restore_at_start(
            kept, cuts, refuse, refuse_err,
            after={("rename", "web_old"): {("ps", ""): "lost"}}
            if "look after it" in how else None)
        want = en(key, name="web @nas", old="web_old")
        _open = key == "recovery_restore_unanswered"
        check(f"the start puts `web_old` back from a "
              f"{'kept note' if kept else 'journal'}, the rename {how}: "
              f"says {key}"
              + (", the note stays, and the start after that finds it"
                 if _open else ""),
              said == want
              and (not _open or (left and _then == en(
                  then, name="web @nas", old="web_old")
                  and d.runs(ORIG) == ["web"]))
              and (_open or key == "recovery_failed"
                   or d.runs(ORIG) == ["web"]),
              f"said {said!r}, note left {left}, then {_then!r}, names "
              f"{d.state}")

# "The update failed and its rollback did not finish" only where
# `web_old` is the container the update started from: a note marked
# failed, both names, `web_old` an older one (another Id) — the start
# says what it said before, both stay.
for old_id, key in ((ORIG, "recovery_rollback_unfinished"),
                    (STALE, "recovery_kept_both")):
    data = tempfile.mkdtemp(prefix="f7-failed-")
    try:
        _cfg = types.SimpleNamespace(
            inflight_file=os.path.join(data, "update_inflight.json"))
        with open(recovery.kept_path(_cfg, "nas", "web"), "w",
                  encoding="utf-8") as f:
            json.dump({"name": "web", "old_name": "web_old", "host": "nas",
                       "ran": True, "id": ORIG, "failed": True,
                       "ts": __import__("time").time()}, f)
        d = Flaky()
        d.state = {"web": ["running", NEW], "web_old": ["exited", old_id]}
        said = start_on(d, data)
        check(f"a failed update's note, both names, `web_old` "
              f"{'the original' if old_id == ORIG else 'an older one'}: "
              f"the start says {key}, both stay",
              said == en(key, name="web @nas", old="web_old")
              and sorted(d.state) == ["web", "web_old"],
              f"said {said!r}, names {sorted(d.state)}")
    finally:
        shutil.rmtree(data, ignore_errors=True)

# ── 4. The pre-tag audit of 3.0.0-beta.1 (F9) ───────────────────────────
class Down(Flaky):
    """The stop reaches the daemon, then the link fails fast (ssh exit
    255) on every call, the stop's own answer included — the auditor's
    probe p1b_link255.py. `down = False` brings the link back."""
    down = False

    def _do(self, verb, target, act):
        if self.down:
            self.calls.append((verb + "-255", target))
            return R(*dropped(verb=verb, target=target))
        if verb == "stop":
            self.calls.append((verb, target))
            act()
            self.down = True
            return R(*dropped(verb=verb, target=target))
        return super()._do(verb, target, act)


class OneLook255(Flaky):
    """The one look after the stop (`inspect --format {{.Id}} web`) is
    refused by the link (ssh 255); everything else answers, and a
    `docker run` onto a name in use is refused as the daemon refuses it
    — the auditor's probe p1_vanish255.py."""
    stopped = False
    looked = 0

    def stop(self, n, **k):
        r = super().stop(n, **k)
        self.stopped = True
        return r

    def run(self, args, timeout=None):
        if (self.stopped and args[:3] == ["inspect", "--format", "{{.Id}}"]
                and args[-1] in ("web", "dep")):
            self.looked += 1
            if self.looked == 1:
                self.calls.append(("inspect-255", args[-1]))
                return R(*dropped(verb="json", target=args[-1]))
        if args and args[0] == "run" and args[-1] in self.state:
            self.calls.append(("run", args[-1]))
            return R(125, "", 'docker: Error response from daemon: Conflict. '
                     f'The container name "/{args[-1]}" is already in use')
        return super().run(args, timeout)


def _touched(d):
    return [c for c in d.calls if c[0] in TOUCH]


# P01: the stop goes through, then the link fails fast on every call. It
# said "auto-removed when stopped and the recreate failed", `web` stayed
# stopped, no note, and the next start said nothing (measured on b7cee1c
# with the auditor's probe).
data = tempfile.mkdtemp(prefix="f9-p1b-")
try:
    d = Down()
    _ok, _msg = update_on(d, data)
    _kept = bool(notes(data))
    d.down = False
    _said = start_on(d, data)
    check("F9 P01: stop through, then every call refused by the link (ssh "
          "255) — not 'auto-removed', a note kept, the message says the "
          "host stopped answering and a restart looks again",
          _ok is False and "auto-removed" not in str(_msg)
          and "stopped answering" in str(_msg) and PROMISE in str(_msg)
          and _kept,
          f"msg {_msg!r}, kept {_kept}, names {d.state}")
    check("…and the next start, the link back, starts `web` again",
          _said == en("recovery_kept_started", name="web @nas")
          and d.runs(ORIG) == ["web"],
          f"said {_said!r}, names {d.state}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# P06: only the look after the stop is refused by the link, everything
# else answers. It took `web` for auto-removed, ran onto its name and
# said "auto-removed … Conflict"; `web` stayed stopped, no note.
data = tempfile.mkdtemp(prefix="f9-p1-")
try:
    d = OneLook255()
    _ok, _msg = update_on(d, data)
    check("F9 P06: the look after the stop refused by the link (ssh 255) is "
          "no 'gone' — the update takes its normal way and goes through",
          _ok is True and "auto-removed" not in str(_msg)
          and d.runs(NEW) == ["web"] and not notes(data),
          f"ok {_ok}, msg {_msg!r}, names {d.state}, notes {notes(data)}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# The other way: the daemon's own "no such container" after the stop is
# gone, and a `--rm` container is rebuilt from the captured config.
data = tempfile.mkdtemp(prefix="f9-rm-")
try:
    d = Vanishing()
    _ok, _msg = update_on(d, data)
    check("F9 P06, other way: 'No such container' after the stop is gone — "
          "rebuilt as a `--rm` container, as before",
          _ok is True and "recreated after auto-remove" in str(_msg)
          and d.runs(NEW) == ["web"],
          f"ok {_ok}, msg {_msg!r}, names {d.state}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# The same look in the dependent recreate: refused by the link, it was
# read as "vanished", nothing was renamed, and the run hit the name.
d = OneLook255()
d.state = {"dep": ["running", ORIG]}
_ok, _msg = dependent_on(d, name="dep")
check("F9 P06: a dependent whose look after the stop is refused by the link "
      "is renamed and recreated, not run onto its own name",
      _ok is True and ("rename", "dep") in d.calls
      and d.runs(NEW) == ["dep"],
      f"returned {(_ok, _msg)!r}, calls {d.calls}, names {d.state}")

# P05: the stop and the kill both reach the daemon and ssh exits 255 on
# each. It said "Couldn't stop container: stop+kill both failed", which
# reads as still running; `web` was stopped, no note, the next start said
# nothing. (Since F13 a stop that comes back in the link's words is
# looked at before any kill — below; the kill here follows a stop whose
# answer timed out.)
data = tempfile.mkdtemp(prefix="f9-p5-")
try:
    d = Flaky({("stop", "web"): "reply", ("kill", "web"): "reply255"})
    _ok, _msg = update_on(d, data)
    _kept = bool(notes(data))
    _said = start_on(d, data)
    check("F9 P05: a kill that comes back with ssh 255 is no answer — the "
          "message says `web` may be stopped, a note is kept",
          _ok is False and "may be stopped or still running" in str(_msg)
          and PROMISE in str(_msg) and _kept,
          f"msg {_msg!r}, kept {_kept}, names {d.state}")
    check("…and the next start starts `web` again",
          _said == en("recovery_kept_started", name="web @nas")
          and d.runs(ORIG) == ["web"],
          f"said {_said!r}, names {d.state}")
finally:
    shutil.rmtree(data, ignore_errors=True)
# The other way: a kill the daemon refuses (rc 1, its own words) is an
# answer — "couldn't stop", no note, as before.
data = tempfile.mkdtemp(prefix="f9-p5b-")
try:
    d = Flaky(refuse={("stop", "web"), ("kill", "web")})
    _ok, _msg = update_on(d, data)
    check("F9 P05, other way: a stop and kill the daemon refuses say "
          "\"Couldn't stop container\", nothing more, no note",
          _ok is False and str(_msg).startswith("Couldn't stop container")
          and "may be stopped" not in str(_msg) and not notes(data)
          and d.runs(ORIG) == ["web"],
          f"msg {_msg!r}, notes {notes(data)}, names {d.state}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# F12: the real CLI never exits 255. Docker exits 1 with ssh's 255 in
# its text, Podman 125 (measured 03.12.2026, `dropped`, PODMAN_DROPPED).
# The P05 fix waited for a 255, so with the real shape a stop and kill
# both lost on the link said "stop+kill both failed" again (the check
# above, with `reply255` now in the real shape). Two more cells: the
# kill lost on Podman's link, and the stop's answer lost while the link
# is back for the kill, which the daemon refuses because `web` no longer
# runs — the stop went through.
data = tempfile.mkdtemp(prefix="f12-s2-podman-")
try:
    d = Flaky({("stop", "web"): "reply"}, refuse={("kill", "web")},
              refuse_err={("kill", "web"): PODMAN_DROPPED})
    _ok, _msg = update_on(d, data)
    _kept = bool(notes(data))
    check("F12: a kill lost on Podman's link (exit 125, its own words) is "
          "no answer — `web` may be stopped, a note is kept",
          _ok is False and "may be stopped or still running" in str(_msg)
          and _kept,
          f"msg {_msg!r}, kept {_kept}, names {d.state}")
finally:
    shutil.rmtree(data, ignore_errors=True)
for _how, _words in (
        ("Docker", None),
        ("Podman", "Error: can only kill running containers. id-web-original "
                   "is in state exited: container state improper")):
    data = tempfile.mkdtemp(prefix="f12-s2-notrunning-")
    try:
        d = Flaky({("stop", "web"): "reply"},
                  refuse={("kill", "web")} if _words else (),
                  refuse_err={("kill", "web"): (125, _words)} if _words
                  else None)
        _ok, _msg = update_on(d, data)
        check(f"F12: the stop went through and its answer was lost, the kill "
              f"after it refused as not running ({_how}'s words) — stopped, "
              f"the update goes on and `web` runs the new image",
              _ok is True and d.runs(NEW) == ["web"] and not notes(data),
              f"returned {(_ok, _msg)!r}, notes {notes(data)}, "
              f"names {d.state}")
    finally:
        shutil.rmtree(data, ignore_errors=True)

# F13: every word `hostcheck.link_lost` reads, driven through a kill
# after a stop whose answer timed out. Each stand-in for a lost link so
# far carried "error during connect" with ssh's "Connection … closed", or
# Podman's words, and the Docker words, the TCP and socket words and the
# "closed" pattern could each go with the suite green (delta audit over
# F12). The shapes as measured on 03.12.2026 (Docker CLI 29.5.3, Podman
# 4.9.3: `-H tcp://127.0.0.1:1`, `-H unix:///…` with no socket there,
# `-H ssh://127.0.0.1:1`); ssh's own line alone for the pattern.
for _how, _rc, _words in (
        ("Docker over ssh, the port refused", 1, dropped(LINK_SSH)[1]),
        ("Docker over TCP, nothing listening", 1,
         "Cannot connect to the Docker daemon at tcp://nas:2375. Is the "
         "docker daemon running?"),
        ("Docker on a socket that is not there", 1,
         "failed to connect to the docker API at unix:///run/nas.sock; "
         "check if the path is correct and if the daemon is running: dial "
         "unix /run/nas.sock: connect: no such file or directory"),
        ("ssh's own line for a dropped connection", 255, DROP)):
    data = tempfile.mkdtemp(prefix="f13-words-")
    try:
        d = Flaky({("stop", "web"): "reply"}, refuse={("kill", "web")},
                  refuse_err={("kill", "web"): (_rc, _words)})
        _ok, _msg = update_on(d, data)
        check(f"F13: a kill that comes back in the link's words ({_how}) is "
              f"no answer — `web` may be stopped, a note is kept",
              _ok is False and "may be stopped or still running" in str(_msg)
              and bool(notes(data)),
              f"msg {_msg!r}, notes {notes(data)}")
    finally:
        shutil.rmtree(data, ignore_errors=True)

# F13: a stop that comes back in the link's words went straight into a
# kill: a stop the link refused never reached the daemon, and once the
# link was back `web` got SIGKILL without a SIGTERM, "killed after stop
# timeout" (delta audit over F12). It looks first now.
for _how, _cuts, _refuse, _after, _want in (
        ("refused by the link, `web` still runs: the stop once more, no kill",
         {}, {("stop", "web")}, None, "updated"),
        ("gone through, its answer lost: `web` is stopped, no kill",
         {("stop", "web"): "reply255"}, set(), None, "updated"),
        ("refused, and the look gets no answer either: no kill, a note",
         {}, {("stop", "web")}, {("stop", "web"): {("inspect", "web"):
                                                    "reply255"}}, "kept")):
    data = tempfile.mkdtemp(prefix="f13-stop-")
    try:
        d = Flaky(_cuts, refuse=_refuse, after=_after,
                  refuse_err={("stop", "web"): dropped(LINK_SSH, "stop")})
        _ok, _msg = update_on(d, data)
        _kills = [c for c in d.calls if c[0] == "kill"]
        if _want == "updated":
            _good = _ok is True and d.runs(NEW) == ["web"] and not _kills
        else:
            _good = (_ok is False and not _kills and bool(notes(data))
                     and "may be stopped or still running" in str(_msg))
        check(f"F13: a stop {_how}", _good,
              f"returned {(_ok, _msg)!r}, calls {d.calls}, names {d.state}")
    finally:
        shutil.rmtree(data, ignore_errors=True)
# The stop that went again after the link came back is a real stop.
data = tempfile.mkdtemp(prefix="f13-stop2-")
try:
    d = Flaky(refuse={("stop", "web")},
              refuse_err={("stop", "web"): dropped(LINK_SSH, "stop")})
    _ok, _msg = update_on(d, data)
    check("F13: …and that `web` got its stop twice, the second one answered",
          [c for c in d.calls if c[0] == "stop"] == [("stop", "web")] * 2,
          f"calls {d.calls}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# F13: a dependent's rename with its answer lost and the look after it
# too. The message said "`web` is stopped" for a container the stop never
# reached (delta audit over F12); and it was English only, beside
# refusals in the reader's language. Since the delta audit over F13 a
# stop that did not happen ends the recreate before the rename (below),
# so only an answered stop comes here.
for _lang, _stop_ok in (("en", True), ("de", True)):
    data = tempfile.mkdtemp(prefix="f13-dep-")
    try:
        _after = {("rename", "web"): {("inspect", "web_old"): "lost"}}
        if not _stop_ok:
            _after[("stop", "web")] = {("inspect", "web"): "lost"}
        d = Flaky({("rename", "web"): "reply255"},
                  refuse=set() if _stop_ok else {("stop", "web")},
                  refuse_err={("stop", "web"): dropped(LINK_SSH, "stop")},
                  after=_after)
        d.data = data
        _tt = get_translator(_lang)
        _ok, _msg = dependent_on(d, patch=lambda c, _l=_lang: setattr(
            c.config, "language", _l))
        _state = _tt("dependent_rename_noanswer_stopped",
                     name="web", old="web_old")
        _want = _tt("dependent_rename_noanswer", old="web_old", state=_state,
                    after=_tt("dependent_rename_noanswer_kept"))
        check(f"F13 ({_lang}): a dependent's rename with no answer, its stop "
              f"{'answered' if _stop_ok else 'refused by the link'} — the "
              f"sentence says {'it is stopped' if _stop_ok else 'whether the stop got through is not known'}, in "
              f"the reader's words",
              _ok is False and str(_msg) == _want
              and _want != "dependent_rename_noanswer"
              and (_lang == "en" or all(
                  _tt(_k, name="web", old="web_old", state="", after="")
                  != en(_k, name="web", old="web_old", state="", after="")
                  for _k in ("dependent_rename_noanswer",
                             "dependent_rename_noanswer_stopped",
                             "dependent_rename_noanswer_kept"))),
              f"returned {(_ok, _msg)!r}, want {_want!r}, calls {d.calls}")
    finally:
        shutil.rmtree(data, ignore_errors=True)

# F12: a dependent's rename went through and its answer was lost to the
# link (the CLI's exit 1). `recreate_dependent` read that as the daemon's
# refusal: "could not rename to web_old — container left untouched",
# while `web` was stopped as `web_old` and no note was kept. Now the
# rename is looked at once: the link back, the recreate goes on; no
# answer there either, a note is kept and the message says the host
# stopped answering, and the next start puts `web` back.
data = tempfile.mkdtemp(prefix="f12-s1-")
try:
    d = Flaky({("rename", "web"): "reply255"})
    d.data = data
    _ok, _msg = dependent_on(d)
    check("F12: a dependent's rename that went through, its answer lost to "
          "the link — looked at once, the recreate goes on",
          _ok is True and d.runs(NEW) == ["web"] and d.where(ORIG) == [],
          f"returned {(_ok, _msg)!r}, names {d.state}")
finally:
    shutil.rmtree(data, ignore_errors=True)
data = tempfile.mkdtemp(prefix="f12-s1b-")
try:
    d = Flaky({("rename", "web"): "reply255"},
              after={("rename", "web"): {("inspect", "web_old"): "lost"}})
    d.data = data
    _ok, _msg = dependent_on(d)
    _note = read_kept(data)
    check("F12: …the look after it lost too — not 'left untouched': the "
          "message says the host stopped answering and a restart looks "
          "again, a note is kept with the original's Id",
          _ok is False and "left untouched" not in str(_msg)
          and "stopped answering" in str(_msg) and PROMISE in str(_msg)
          and (_note or {}).get("id") == ORIG
          and d.where(ORIG) == ["web_old"],
          f"returned {(_ok, _msg)!r}, note {_note}, names {d.state}")
    d.cuts.clear()
    _said = start_on(d, data)
    check("F12: …and the next start, the link back, puts `web` back and "
          "starts it",
          _said == en("recovery_restored", name="web @nas")
          and d.runs(ORIG) == ["web"],
          f"said {_said!r}, names {d.state}")
finally:
    shutil.rmtree(data, ignore_errors=True)
# Review of 1391caf: the same, with the note not written after the
# rename. The message still promised that a restart looks again, with
# nothing there for it to find; and neither end wrote a history row,
# though the restart-dependents button has nowhere else to show them on
# a Web-only install (M3).
for _kept in (True, False):
    data = tempfile.mkdtemp(prefix="f12-s1c-")
    try:
        d = Flaky({("rename", "web"): "reply255"},
                  after={("rename", "web"): {("inspect", "web_old"): "lost"}})
        d.data = data
        d.history = []
        _ok, _msg = dependent_on(d, patch=None if _kept else (
            lambda c: setattr(c, "_mark_inflight", lambda *a, **k: False)))
        _note = read_kept(data)
        if _kept:
            check("F12 review: a dependent's rename with no answer, the note "
                  "kept — the promise stays, and a history row says it",
                  _ok is False and PROMISE in str(_msg) and _note
                  and [h[2:] for h in d.history] == [(False, str(_msg))],
                  f"returned {(_ok, _msg)!r}, note {_note}, "
                  f"history {d.history}")
        else:
            check("F12 review: …the note not written — no promise of a "
                  "restart that finds nothing: it needs a look by hand, "
                  "and a history row says it",
                  _ok is False and "looks again" not in str(_msg)
                  and "stopped answering" in str(_msg)
                  and "by hand" in str(_msg) and _note is None
                  and [h[2:] for h in d.history] == [(False, str(_msg))],
                  f"returned {(_ok, _msg)!r}, note {_note}, "
                  f"history {d.history}")
    finally:
        shutil.rmtree(data, ignore_errors=True)
# The other way: a rename the daemon refuses, and the look after it says
# so (`web` still there, no `web_old`), is a refusal as before.
d = Flaky(refuse={("rename", "web")})
_ok, _msg = dependent_on(d)
check("F12, other way: a dependent's rename the daemon refuses still says "
      "it was not renamed",
      _ok is False and "could not rename to web_old" in str(_msg)
      and d.where(ORIG) == ["web"],
      f"returned {(_ok, _msg)!r}, names {d.state}")

# P03: the note cannot be written (here: the folder is a file, which no
# user can write into, root included). The rule "never remove the only
# copy" stands on that note; without it the update went ahead, and a
# later update removed the original `web_old` it should have held.
data = tempfile.mkdtemp(prefix="f9-p3-")
try:
    blocker = os.path.join(data, "notadir")
    open(blocker, "w").close()
    d = Flaky()
    _hist = []
    _ok, _msg = update_on(d, blocker, history=_hist)
    _want = en("update_note_unwritable", name="web", path=blocker)
    check("F9 P03: a note that cannot be written — the update is not "
          "begun: no stop, no rename, `web` runs as before, said in one "
          "sentence",
          _ok is False and str(_msg) == _want and not _touched(d)
          and d.runs(ORIG) == ["web"],
          f"msg {_msg!r}, touched {_touched(d)}, names {d.state}")
    check("…and its history row says the same",
          [h[2:] for h in _hist] == [(False, _want)],
          f"history {_hist}")
    d = Flaky()
    d.data = blocker
    _ok, _msg = dependent_on(d)
    check("F9 P03: the same for a dependent recreate — nothing touched",
          _ok is False and str(_msg) == _want and not _touched(d)
          and d.runs(ORIG) == ["web"],
          f"msg {_msg!r}, touched {_touched(d)}, names {d.state}")
    # The note written in the moment between the look and the rename
    # fails after all: no rename on an unwritten note, and `web` is
    # started again.
    d = Flaky()
    _ok, _msg = update_on(d, blocker,
                          patch=lambda c: setattr(c, "_note_unwritable",
                                                  lambda: ""))
    check("F9 P03: a note that fails right before the rename — no rename, "
          "`web` started again, said",
          _ok is False and ("rename", "web") not in d.calls
          and d.runs(ORIG) == ["web"] and "not renamed" in str(_msg)
          and "runs again" in str(_msg),
          f"msg {_msg!r}, calls {d.calls}, names {d.state}")
    # F12: that sentence was English only; it is in the reader's
    # language now, like `update_note_unwritable`.
    d = Flaky()
    _de = get_translator("de")

    def _late_de(c):
        c._note_unwritable = lambda: ""
        c.config.language = "de"
    _ok, _msg = update_on(d, blocker, patch=_late_de)
    check("F12: a note that fails right before the rename is said in the "
          "reader's language (German here)",
          _ok is False and str(_msg) == _de(
              "update_note_late", path=blocker, name="web",
              after=_de("update_note_late_runs"))
          and _de("update_note_late_runs") != "update_note_late_runs"
          and _de("update_note_late", path="x", name="y", after="")
          != en("update_note_late", path="x", name="y", after=""),
          f"msg {_msg!r}")
    # A `web` that was not running before the update is left stopped,
    # and the sentence says so; it is not started.
    d = Flaky()
    d.state["web"][0] = "exited"
    _ok, _msg = update_on(d, blocker,
                          patch=lambda c: setattr(c, "_note_unwritable",
                                                  lambda: ""))
    check("F12: …a `web` that was stopped before the update is not started "
          "there, and the sentence says it is stopped as before",
          _ok is False and ("start", "web") not in d.calls
          and ("rename", "web") not in d.calls
          and "as it was before the update" in str(_msg),
          f"msg {_msg!r}, calls {d.calls}")
    # F13: the start after it, refused or not answered: the sentence
    # must not say it runs again (delta audit over F12 — the mapping had
    # no check).
    for _how, _kw, _after in (
            ("refused", {"refuse": {("start", "web")}},
             "update_note_late_not_started"),
            ("not answered", {"cuts": {("start", "web"): "lost"}},
             "update_note_late_unknown")):
        d = Flaky(**_kw)
        _ok, _msg = update_on(d, blocker,
                              patch=lambda c: setattr(c, "_note_unwritable",
                                                      lambda: ""))
        _want = en("update_note_late", path=blocker, name="web",
                   after=en(_after))
        check(f"F13: …a `web` whose start after it is {_how} — the sentence "
              f"says so, not that it runs again",
              _ok is False and str(_msg) == _want
              and en("update_note_late_runs") not in str(_msg),
              f"msg {_msg!r}, want {_want!r}")
finally:
    shutil.rmtree(data, ignore_errors=True)
# The other way: a folder that takes the note — the update goes through.
data = tempfile.mkdtemp(prefix="f9-p3b-")
try:
    d = Flaky()
    _ok, _msg = update_on(d, data)
    check("F9 P03, other way: a folder that takes the note — updated",
          _ok is True and d.runs(NEW) == ["web"],
          f"ok {_ok}, msg {_msg!r}, names {d.state}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# P08: an update held by an earlier kept note ("Not updated: …") wrote no
# history row, so a Web-only install saw nothing.
data = tempfile.mkdtemp(prefix="f9-p8-")
try:
    d = Flaky()
    d.state = {"web": ["running", NEW], "web_old": ["exited", ORIG]}
    kept_note(data, id=ORIG, ran=True, failed=True)
    _hist = []
    _ok, _msg = update_on(d, data, history=_hist)
    check("F9 P08: a held update writes its history row with the sentence",
          _ok is False and str(_msg).startswith("Not updated:")
          and [h[2:] for h in _hist] == [(False, str(_msg))],
          f"msg {_msg!r}, history {_hist}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# F12: the same for a dependent's recreate (the restart-dependents
# button): held by a kept note, or refused because the note cannot be
# written — neither wrote a history row.
data = tempfile.mkdtemp(prefix="f12-m3-")
try:
    d = Flaky()
    d.data = data
    d.history = []
    d.state = {"web": ["running", NEW], "web_old": ["exited", ORIG]}
    kept_note(data, id=ORIG, ran=True, failed=True)
    _ok, _msg = dependent_on(d)
    check("F12: a held dependent recreate writes its history row with the "
          "sentence",
          _ok is False and str(_msg).startswith("Not recreated:")
          and [h[2:] for h in d.history] == [(False, str(_msg))],
          f"msg {_msg!r}, history {d.history}")
    blocker = os.path.join(data, "notadir")
    open(blocker, "w").close()
    d = Flaky()
    d.data = blocker
    d.history = []
    _ok, _msg = dependent_on(d)
    check("F12: …and so does one refused because its note cannot be written",
          _ok is False and [h[2:] for h in d.history] == [
              (False, en("update_note_unwritable", name="web",
                         path=blocker))],
          f"msg {_msg!r}, history {d.history}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# F12: a full data directory. The refusal said "can't write my note"
# without the cause. The cause is said now — in the reader's words, with
# what to do — and since F13 it starts no cleanup (test_disk_pressure).
import errno                                                # noqa: E402
for _code, _key in ((errno.ENOSPC, "update_note_nospace"),
                    (errno.EROFS, "update_note_unwritable")):
    data = tempfile.mkdtemp(prefix="f12-m2-")
    _real_fsync = os.fsync

    def _full(fd, _c=_code):
        raise OSError(_c, os.strerror(_c))
    try:
        d = Flaky()
        os.fsync = _full
        try:
            _ok, _msg = update_on(d, data)
        finally:
            os.fsync = _real_fsync
        check(f"F12: a note that cannot be written for {errno.errorcode[_code]}"
              f" — {_key}, nothing touched",
              _ok is False and str(_msg) == en(_key, name="web", path=data)
              and en(_key, name="web", path=data) != _key
              and not _touched(d) and d.runs(ORIG) == ["web"],
              f"msg {_msg!r}, touched {_touched(d)}")
    finally:
        os.fsync = _real_fsync
        shutil.rmtree(data, ignore_errors=True)

# F13: the note right before the rename, on a disk that filled up after
# the probe: the late refusal said "couldn't be written" without the
# cause the early one names (delta audit over F12). It names it now, and
# says what to do; `web` is started again as before.
import update_checker as _uc_mod                            # noqa: E402
for _code, _key in ((errno.ENOSPC, "update_note_late_nospace"),
                    (errno.EROFS, "update_note_late")):
    data = tempfile.mkdtemp(prefix="f13-late-")
    _real_aw = None

    def _late_full(c, _c=_code):
        c._note_unwritable = lambda: ""
        import container_store as _cs

        def _boom(*a, **k):
            raise OSError(_c, os.strerror(_c))
        c._restore_aw = (_cs, _cs.atomic_write_json)
        _cs.atomic_write_json = _boom
    _cap = []
    try:
        d = Flaky()
        _ok, _msg = update_on(d, data,
                              patch=lambda c: (_late_full(c), _cap.append(c)))
    finally:
        for _c in _cap:
            _cs, _f = _c._restore_aw
            _cs.atomic_write_json = _f
        shutil.rmtree(data, ignore_errors=True)
    _want = en(_key, path=data, name="web", after=en("update_note_late_runs"))
    check(f"F13: a note that fails right before the rename for "
          f"{errno.errorcode[_code]} — {_key}, `web` not renamed and "
          f"started again",
          _ok is False and str(_msg) == _want and _want != _key
          and ("rename", "web") not in d.calls and d.runs(ORIG) == ["web"],
          f"msg {_msg!r}, want {_want!r}, calls {d.calls}")

# F13: a refusal before anything was touched carries no "rebuilt from its
# inspect data … missing on the new container" note: there is no new
# container (delta audit over F12, #39 — the compose fallback appended
# it to the refusal, because the losses were worked out before it).
_real_losses = _uc_mod.compose_fallback_losses
_uc_mod.compose_fallback_losses = lambda *a, **k: ["cap_add"]
try:
    for _how in ("held by a kept note", "note unwritable",
                 "note fails right before the rename"):
        data = tempfile.mkdtemp(prefix="f13-loss-")
        blocker = os.path.join(data, "notadir")
        open(blocker, "w").close()
        _cap = []

        def _grab(c, _h=_how):
            _cap.append(c)
            if _h == "note fails right before the rename":
                c._note_unwritable = lambda: ""
        try:
            d = Flaky()
            if _how == "held by a kept note":
                d.state = {"web": ["running", NEW], "web_old": ["exited", ORIG]}
                kept_note(data, id=ORIG, ran=True, failed=True)
                blocker = data
            _ok, _msg = update_on(d, blocker, patch=_grab)
            _note = _cap[0]._fallback_loss_note() if _cap else "?"
        finally:
            shutil.rmtree(data, ignore_errors=True)
        check(f"F13: a refusal ({_how}) leaves no rebuild-losses note for "
              f"the compose fallback to append",
              _ok is False and _note == "",
              f"msg {_msg!r}, losses note {_note!r}")
    # F14: and the refusals at the stop and the rename, which kept the
    # losses: "Couldn't stop container" and "Couldn't back up" came with
    # "missing on the new container" (delta audit over F13).
    for _how, _flaky in (
            ("stop and kill refused by the daemon",
             lambda: Flaky(refuse={("stop", "web"), ("kill", "web")})),
            ("stop refused by the link, the look after it unanswered",
             lambda: Flaky(refuse={("stop", "web")},
                           refuse_err={("stop", "web"):
                                       dropped(LINK_SSH, "stop")},
                           after={("stop", "web"): {("inspect", "web"):
                                                    "reply255"}})),
            ("rename refused by the daemon",
             lambda: Flaky(refuse={("rename", "web")}))):
        data = tempfile.mkdtemp(prefix="f14-loss-")
        _cap = []
        try:
            d = _flaky()
            _ok, _msg = update_on(d, data, patch=_cap.append)
            _note = _cap[0]._fallback_loss_note() if _cap else "?"
        finally:
            shutil.rmtree(data, ignore_errors=True)
        check(f"F14: a refusal ({_how}) leaves no rebuild-losses note for "
              f"the compose fallback to append",
              _ok is False and _note == ""
              and not [c for c in d.calls if c[0] == "run"],
              f"msg {_msg!r}, losses note {_note!r}, calls {d.calls}")
    # F15: and the ends in the `except` that come before any `docker
    # run`: a rename with no answer that did not happen, and the link
    # lost while the old `web_old` is cleared after the stop. Both said
    # "missing on the new container" under "`web` is stopped" (delta
    # audit over F14, measured with this stand-in).
    for _how, _flaky in (
            ("rename with no answer, not done",
             lambda: Flaky(cuts={("rename", "web"): "lost"})),
            ("link lost clearing web_old after the stop",
             lambda: Flaky(cuts={("rm", "web_old"): "lost"})),
            ("rename with no answer, the look after it unanswered",
             lambda: Flaky(cuts={("rename", "web"): "lost"},
                           after={("rename", "web"): {("inspect", "web_old"):
                                                      "lost"}}))):
        data = tempfile.mkdtemp(prefix="f15-loss-")
        _cap = []
        try:
            d = _flaky()
            _ok, _msg = update_on(d, data, patch=_cap.append)
            _note = _cap[0]._fallback_loss_note() if _cap else "?"
        finally:
            shutil.rmtree(data, ignore_errors=True)
        check(f"F15: an end in the except before any run ({_how}) leaves no "
              f"rebuild-losses note for the compose fallback to append",
              _ok is False and _note == "" and "stopped" in str(_msg)
              and not [c for c in d.calls if c[0] == "run"],
              f"msg {_msg!r}, losses note {_note!r}, calls {d.calls}")
    # …while a `docker run` that went out and lost its answer may have
    # built the new container: the note stays.
    data = tempfile.mkdtemp(prefix="f15-loss-run-")
    _cap = []
    try:
        d = Flaky(cuts={("run", "web"): "reply"})
        _ok, _msg = update_on(d, data, patch=_cap.append)
        _note = _cap[0]._fallback_loss_note() if _cap else ""
    finally:
        shutil.rmtree(data, ignore_errors=True)
    check("F15, other way: a run that went out with no answer keeps the "
          "rebuild-losses note",
          _ok is False and "cap_add" in _note
          and ("run", "web") in d.calls,
          f"msg {_msg!r}, losses note {_note!r}, calls {d.calls}")
    # F16 C: and so does the run that recreates a `--rm` container that
    # went with its stop, the other `docker run` of `_update_standalone`.
    # Nothing held that half (delta audit 6 over F15).
    data = tempfile.mkdtemp(prefix="f16-loss-rm-")
    _cap = []
    try:
        d = Vanishing(cuts={("run", "web"): "reply"})
        _ok, _msg = update_on(d, data, patch=_cap.append)
        _note = _cap[0]._fallback_loss_note() if _cap else ""
    finally:
        shutil.rmtree(data, ignore_errors=True)
    check("F16: the recreate of a `--rm` container gone with its stop, its "
          "run gone out with no answer, keeps the rebuild-losses note",
          _ok is False and "cap_add" in _note
          and ("run", "web") in d.calls
          and not [c for c in d.calls if c[:2] == ("rename", "web")],
          f"msg {_msg!r}, losses note {_note!r}, calls {d.calls}")
    # The other way: an update that did rebuild still names what it lost.
    data = tempfile.mkdtemp(prefix="f13-loss-ok-")
    _cap = []
    try:
        d = Flaky()
        _ok, _msg = update_on(d, data, patch=_cap.append)
        _note = _cap[0]._fallback_loss_note() if _cap else ""
    finally:
        shutil.rmtree(data, ignore_errors=True)
    check("F13, other way: an update that rebuilt still names what the "
          "rebuild dropped",
          _ok is True and "cap_add" in _note, f"ok {_ok}, note {_note!r}")
finally:
    _uc_mod.compose_fallback_losses = _real_losses

# ── F14: delta audit over F13 ──────────────────────────────────────
def _twice(d, verb="stop", target="web"):
    """`d` refuses `verb target` a second time, in the same words."""
    seen = [0]
    real = d._do

    def _do(v, t, act):
        if (v, t) == (verb, target):
            seen[0] += 1
            if seen[0] == 2:
                d.refuse.add((verb, target))
        return real(v, t, act)
    d._do = _do
    return d


# H: a stop the link refuses a second time, after a look that says
# `web` runs, ends without a kill: nothing checked it, and `if runs is
# None` alone sent `web` SIGKILL without a SIGTERM once the link was
# back.
data = tempfile.mkdtemp(prefix="f14-stop2x-")
try:
    d = _twice(Flaky(refuse={("stop", "web")},
                     refuse_err={("stop", "web"): dropped(LINK_SSH, "stop")}))
    _ok, _msg = update_on(d, data)
    check("F14: a stop the link refuses twice, the look between saying it "
          "runs: no kill, nothing renamed, a note",
          _ok is False
          and [c for c in d.calls if c[0] in ("stop", "kill")]
          == [("stop", "web")] * 2
          and ("rename", "web") not in d.calls and bool(notes(data))
          and "may be stopped or still running" in str(_msg),
          f"returned {(_ok, _msg)!r}, calls {d.calls}, notes {notes(data)}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# E: a dependent whose stop did not happen is left as it is. The stop
# was read for its wording only: the running original was renamed, a
# second copy ran in the same network namespace beside it, and the
# original went with `rm -f` while it ran (delta audit over F13).
for _how, _make, _lost in (
        ("the daemon refuses the stop and the kill",
         lambda: Flaky(refuse={("stop", "web"), ("kill", "web")}), False),
        ("the link refuses the stop twice, the look between saying it runs",
         lambda: _twice(Flaky(refuse={("stop", "web")},
                              refuse_err={("stop", "web"):
                                          dropped(LINK_SSH, "stop")})),
         True),
        ("the link refuses the stop and the look after it",
         lambda: Flaky(refuse={("stop", "web")},
                       refuse_err={("stop", "web"): dropped(LINK_SSH, "stop")},
                       after={("stop", "web"): {("inspect", "web"):
                                                "reply255"}}), True)):
    data = tempfile.mkdtemp(prefix="f14-dep-")
    try:
        d = _make()
        d.data = data
        d.history = []
        _ok, _msg = dependent_on(d)
        _after = d.calls[[c[0] for c in d.calls].index("stop"):]
        check(f"F14: a dependent where {_how}: not recreated — nothing "
              f"renamed, run or removed after the stop",
              _ok is False and str(_msg).startswith("Couldn't stop container")
              and not [c for c in _after if c[0] in ("rename", "run", "rm")]
              and d.state.get("web") == ["running", ORIG]
              and "web_old" not in d.state,
              f"returned {(_ok, _msg)!r}, calls {d.calls}, names {d.state}")
        check(f"F14: …({_how}) with a history row, and "
              + ("a note for the next start, as the host may have taken the "
                 "stop" if _lost else "no note: the daemon said no"),
              any(not h[2] and h[3] == str(_msg) for h in d.history)
              and bool([f for f in os.listdir(data) if ".kept." in f
                        and f.endswith(".json")]) == _lost
              and (("may be stopped or still running" in str(_msg)) == _lost),
              f"msg {_msg!r}, history {d.history}, files "
              f"{sorted(os.listdir(data))}")
    finally:
        shutil.rmtree(data, ignore_errors=True)


# F15 C: the same refusal, the other halves of its condition (delta audit
# over F14). A stop that timed out and a kill with no answer either is
# the host going quiet (`host_lost`), not the daemon's no: a note, and
# "may be stopped". Nothing drove that half.
def _dep(d, lang=None, patch=None):
    data = tempfile.mkdtemp(prefix="f15-dep-")
    try:
        d.data = data
        d.history = []

        def _p(c):
            if lang:
                c.config.language = lang
            if patch:
                patch(c)
        _ok, _msg = dependent_on(d, patch=_p)
        _kept = [f for f in os.listdir(data) if ".kept." in f
                 and f.endswith(".json")]
    finally:
        shutil.rmtree(data, ignore_errors=True)
    return _ok, _msg, _kept


d = Flaky(cuts={("stop", "web"): "lost", ("kill", "web"): "lost"})
_ok, _msg, _kept = _dep(d)
_after = d.calls[[c[0] for c in d.calls].index("stop"):]
check("F15: a dependent whose stop and kill got no answer: not recreated, a "
      "note for the next start, \"may be stopped\"",
      _ok is False and str(_msg).startswith("Couldn't stop container")
      and "may be stopped or still running" in str(_msg) and bool(_kept)
      and not [c for c in _after if c[0] in ("rename", "run", "rm")]
      and any(h[3] == str(_msg) for h in d.history),
      f"returned {(_ok, _msg)!r}, calls {d.calls}, kept {_kept}")


# …and a `--rm` dependent the failed stop took away is no stop that did
# not happen: it is recreated from what was read before, as before F14.
class _GoneOnStop(Flaky):
    def stop(self, n, **k):
        def act():
            self.state.pop(n, None)
            return R()
        self._do("stop", n, act)
        raise subprocess.TimeoutExpired(
            ["docker", "-H", "ssh://nas", "stop", n], 30)


d = _GoneOnStop()
_ok, _msg, _kept = _dep(d)
check("F15: a --rm dependent gone after a failed stop is recreated, not "
      "refused",
      (_ok, str(_msg)) == (True, "recreated")
      and (d.state.get("web") or [None])[0] == "running",
      f"returned {(_ok, _msg)!r}, calls {d.calls}, names {d.state}")


# …and what the stop said is read right after it: a stop of another
# container on the same checker in between (the /groups button runs its
# own thread) took "no answer" for the daemon's no, and the note went.
def _between(c):
    real = c._container_exists

    def _exists(n):
        c._stop_container("other")
        return real(n)
    c._container_exists = _exists


d = Flaky(refuse={("stop", "web")},
          refuse_err={("stop", "web"): dropped(LINK_SSH, "stop")},
          after={("stop", "web"): {("inspect", "web"): "reply255"}})
_ok, _msg, _kept = _dep(d, patch=_between)
check("F15: a dependent's stop with no answer keeps its note when another "
      "stop runs on the same checker right after",
      _ok is False and "may be stopped or still running" in str(_msg)
      and bool(_kept),
      f"returned {(_ok, _msg)!r}, kept {_kept}")

# …and in the reader's language, both of them: the refusal was the one
# sentence on this path left in English (the rename's beside it is not).
_de15 = get_translator("de")
_P15 = "Couldn't stop container: "
for _how, _make, _lost in (
        ("the daemon refuses the stop and the kill",
         lambda: Flaky(refuse={("stop", "web"), ("kill", "web")}), False),
        ("stop and kill without an answer",
         lambda: Flaky(cuts={("stop", "web"): "lost",
                             ("kill", "web"): "lost"}), True)):
    _ok, _en_msg, _ = _dep(_make())
    _detail = str(_en_msg)[len(_P15):].split(" — the host stopped")[0]
    # Since B18 the stop's own words are German too ("kill failed: …",
    # "stop+kill both failed: …"); what the CLI said stays as it was.
    _detail = _de15("upd_kill_failed" if _lost else "upd_stop_kill_failed",
                    detail=_detail.split(": ", 1)[-1])
    d = _make()
    _ok, _msg, _kept = _dep(d, lang="de")
    _want = (_de15("dependent_stop_noanswer", detail=_detail, name="web",
                   after=_de15("dependent_rename_noanswer_kept"))
             if _lost else _de15("dependent_stop_failed", detail=_detail))
    check(f"F15 (de): a dependent where {_how} says so in German, history "
          f"row included",
          _ok is False and str(_en_msg).startswith(_P15)
          and str(_msg) == _want and _want.split(":")[0] != _P15[:-2]
          and any(h[3] == _want for h in d.history),
          f"en {_en_msg!r}, de {_msg!r}, want {_want!r}")

# C: a full /data, with the real history writer. The refusal says /data
# is full — then its own history row hit the same full directory, raised
# ENOSPC, the except handler's row raised again, and the bare "[Errno 28]"
# went up instead (delta audit over F13). Measured before with the real
# `_save_history` and `os.fsync` failing: "raised OSError: [Errno 28]".
def _real_history(c, data):
    c.config.history_file = os.path.join(data, "update_history.json")
    c._save_history = types.MethodType(UpdateChecker._save_history, c)


data = tempfile.mkdtemp(prefix="f14-full-")
_real_fsync = os.fsync


def _full(fd):
    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
try:
    d = Flaky()
    os.fsync = _full
    try:
        _ok, _msg = update_on(d, data,
                              patch=lambda c: _real_history(c, data))
    finally:
        os.fsync = _real_fsync
    check("F14: on a full /data the refusal comes back though its history "
          "row cannot be written",
          _ok is False and str(_msg) == en("update_note_nospace", name="web",
                                           path=data)
          and not _touched(d),
          f"returned {(_ok, _msg)!r}")
finally:
    os.fsync = _real_fsync
    shutil.rmtree(data, ignore_errors=True)
# …and the late one, a disk that filled up right before the rename.
data = tempfile.mkdtemp(prefix="f14-full-late-")
import container_store as _cs14                             # noqa: E402
_real_aw14 = _cs14.atomic_write_json


def _late14(c):
    _real_history(c, data)
    c._note_unwritable = lambda: ""

    def _boom(*a, **k):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
    _cs14.atomic_write_json = _boom
try:
    d = Flaky()
    _ok, _msg = update_on(d, data, patch=_late14)
finally:
    _cs14.atomic_write_json = _real_aw14
    shutil.rmtree(data, ignore_errors=True)
check("F14: …and the late one, `web` started again",
      _ok is False and str(_msg) == en(
          "update_note_late_nospace", path=data, name="web",
          after=en("update_note_late_runs"))
      and d.runs(ORIG) == ["web"],
      f"returned {(_ok, _msg)!r}, calls {d.calls}")
# …and a dependent's refusal, too.
data = tempfile.mkdtemp(prefix="f14-full-dep-")
try:
    d = Flaky()
    d.data = data
    os.fsync = _full
    try:
        _ok, _msg = dependent_on(d, patch=lambda c: _real_history(c, data))
    finally:
        os.fsync = _real_fsync
    check("F14: …and a dependent's",
          _ok is False and str(_msg) == en("update_note_nospace", name="web",
                                           path=data),
          f"returned {(_ok, _msg)!r}")
finally:
    os.fsync = _real_fsync
    shutil.rmtree(data, ignore_errors=True)

# P04: a later dependent recreate that went through left the note an
# earlier, failed one kept; `web`, stopped by hand afterwards, was started
# again at the next start ("cut off when its host stopped answering").
data = tempfile.mkdtemp(prefix="f9-p4-")
try:
    d = Flaky()
    d.data = data
    kept_note(data, id=STALE, ran=True)
    _ok, _msg = dependent_on(d)
    _left = read_kept(data)
    d.state["web"][0] = "exited"            # stopped by hand afterwards
    _said = start_on(d, data)
    check("F9 P04: a dependent recreate that went through drops the note an "
          "earlier one kept; the next start leaves a `web` stopped by hand",
          _ok is True and _left is None and _said == ""
          and not d.runs(NEW),
          f"returned {(_ok, _msg)!r}, note {_left}, said {_said!r}, names "
          f"{d.state}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# P13: the restart-dependents button runs `recreate_dependent` without the
# update lock. Its failure path wrote the host's one journal and deleted
# it — the note of `web`'s update between its rename and its run on the
# same host (the auditor's probe p2_dep_journal.py).
for _how, _refuse, _cuts in (
        ("its rollback's start refused",
         {("run", "dep"), ("start", "dep")}, {}),
        ("its rollback's rename back refused",
         {("run", "dep"), ("rename", "dep_old")}, {}),
        ("its rollback got no answer about `dep_old`",
         {("run", "dep")}, {("inspect", "dep_old"): "lost"})):
    data = tempfile.mkdtemp(prefix="f9-p13-")
    try:
        d = Flaky(_cuts, refuse=_refuse)
        d.data = data
        d.state = {"web_old": ["exited", ORIG], "dep": ["running", STALE]}
        _cfg = types.SimpleNamespace(
            inflight_file=os.path.join(data, "update_inflight.json"))
        _journal = recovery.inflight_path(_cfg, "nas")
        _rec = {"name": "web", "old_name": "web_old", "image": "nginx:1.26",
                "host": "nas", "ts": __import__("time").time(), "ran": True,
                "id": ORIG}
        with open(_journal, "w", encoding="utf-8") as f:
            json.dump(_rec, f)
        _ok, _msg = dependent_on(d, name="dep")
        try:
            with open(_journal, encoding="utf-8") as f:
                _after = json.load(f)
        except OSError:
            _after = None
        _dep = recovery.read_inflight(
            _cfg, path=recovery.kept_path(_cfg, "nas", "dep"))
        _want_note = "start refused" not in _how
        check(f"F9 P13: a dependent recreate that fails, {_how}, leaves "
              f"another update's journal on its host as it was"
              + (", and keeps its own case as a note of its own"
                 if _want_note else ""),
              _ok is False and _after == _rec
              and (_dep is not None) == _want_note
              and (not _want_note or _dep.get("name") == "dep"),
              f"msg {_msg!r}, journal after {_after}, dep note {_dep}")
    finally:
        shutil.rmtree(data, ignore_errors=True)

# P07: the guard `or not renamed` in the dependent's failure path. A
# `--rm` sidecar vanishes at its stop, an older `web_old` whose clear was
# refused, the run refused: nothing renamed, so nothing to keep. A kept
# note there made the next start put the older `web_old` in `web`'s place
# and say "restored and started". The check in 2b had no notes and no
# start, so it could not see that.
data = tempfile.mkdtemp(prefix="f9-p7-")
try:
    d = Vanishing(stale=True, refuse={("rm", "web_old"), ("run", "web")})
    d.data = data
    _r = dependent_on(d)
    _kept = read_kept(data)
    d.refuse.clear()
    _said = start_on(d, data)
    check("F9 P07: a dependent recreate that renamed nothing keeps no note, "
          "and the next start does not put an earlier `web_old` in `web`'s "
          "place",
          _kept is None and d.where(STALE) == ["web_old"]
          and "web" not in d.state and _said == "",
          f"returned {_r!r}, note {_kept}, said {_said!r}, names {d.state}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# P12: the hold on a `web_old` a kept note points to lasts the whole day,
# not only at age 0. Every check held at 0 or released past a day; a hold
# that ended after an hour stayed green.
for _age in (60, 3600, 12 * 3600, recovery.INFLIGHT_TRUST_SECONDS - 120):
    data = tempfile.mkdtemp(prefix="f9-p12-")
    try:
        d = Flaky()
        d.state = {"web": ["running", NEW], "web_old": ["exited", ORIG]}
        kept_note(data, id=ORIG, ran=True, failed=True)
        age_kept(data, _age)
        _ok, _msg = update_on(d, data)
        check(f"F9 P12: a kept note {_age // 60} minutes old still holds "
              f"`web_old` — not updated, the original there",
              _ok is False and str(_msg).startswith("Not updated:")
              and d.where(ORIG) == ["web_old"],
              f"msg {_msg!r}, names {d.state}")
    finally:
        shutil.rmtree(data, ignore_errors=True)

# P19: the rollback's start went through, ssh exited 255, and the one look
# after it was refused by the link as well: "not known", a note, and not
# "did not start again; it needs a hand" while it runs.
class LookRefused(Flaky):
    def run(self, args, timeout=None):
        if (("start", "web") in self.calls and args[:2] == ["inspect",
                                                             "--format"]
                and args[2] == "{{.State.Running}}" and args[-1] == "web"):
            self.calls.append(("inspect-255", "web"))
            return R(*dropped(verb="json", target="web"))
        return super().run(args, timeout)


data = tempfile.mkdtemp(prefix="f9-p19-")
try:
    d = LookRefused({("start", "web"): "reply255"})
    _ok, _msg = update_on(d, data, health="unhealthy")
    _kept = bool(notes(data))
    check("F9 P19: a rollback start answered with ssh 255 and a look the "
          "link refused — 'not known', a note kept, nothing about 'did not "
          "start again'",
          _ok is False and "did not answer its start" in str(_msg)
          and "did not start again" not in str(_msg) and _kept
          and d.runs(ORIG) == ["web"],
          f"msg {_msg!r}, kept {_kept}, names {d.state}")
finally:
    shutil.rmtree(data, ignore_errors=True)


# P26: a kept note whose rename back gets no answer stays where it is.
# `_keep_for_next_start` moves a host journal to a kept note; for a note
# that already is one it returns at once. Without that, the host's
# journal — left in place, for another container — was moved over web's
# kept note, and that note was lost. Nothing guarded the return.
data = tempfile.mkdtemp(prefix="f9-p26-")
try:
    _cfg = types.SimpleNamespace(
        inflight_file=os.path.join(data, "update_inflight.json"))
    kept_note(data, id=ORIG, ran=True)
    _kp = recovery.kept_path(_cfg, "nas", "web")
    _before = read_kept(data)
    _jp = recovery.inflight_path(_cfg, "nas")
    _jrec = {"name": "db", "old_name": "db_old", "host": "nas",
             "ts": __import__("time").time()}
    with open(_jp, "w", encoding="utf-8") as f:
        json.dump(_jrec, f)
    d = Flaky({("rename", "web_old"): "lost"},
              after={("rename", "web_old"): {("ps", ""): "lost"}})
    d.state = {"web_old": ["exited", ORIG]}
    with contextlib.redirect_stdout(io.StringIO()):
        _said = recovery.recover_interrupted_update(_cfg, d, en, host="nas",
                                                    path=_kp)
    _j_after = json.load(open(_jp, encoding="utf-8")) if os.path.exists(
        _jp) else None
    check("F9 P26: a kept note whose rename back got no answer stays as it "
          "was, and the host's journal beside it is not moved over it",
          _said == en("recovery_restore_unanswered", name="web @nas",
                      old="web_old")
          and read_kept(data) == _before and _j_after == _jrec,
          f"said {_said!r}, note {read_kept(data)}, journal {_j_after}")
finally:
    shutil.rmtree(data, ignore_errors=True)


# P09: the host's journal, both names, and `web` not running. The start
# took "`web` exists" for a finished swap and removed `web_old`, the
# original — also where `web` was a new container that exited, crash-
# loops or was only created, because Docksentry died while it waited for
# its health (the auditor's scenario, measured).
def journal_start(web_state, web_id=NEW):
    data = tempfile.mkdtemp(prefix="f9-p9-")
    try:
        _cfg = types.SimpleNamespace(
            inflight_file=os.path.join(data, "update_inflight.json"))
        with open(recovery.inflight_path(_cfg, "nas"), "w",
                  encoding="utf-8") as f:
            json.dump({"name": "web", "old_name": "web_old", "host": "nas",
                       "ran": True, "id": ORIG,
                       "ts": __import__("time").time()}, f)
        d = Flaky()
        d.state = {"web": [web_state, web_id], "web_old": ["exited", ORIG]}
        said = start_on(d, data)
        return said, d, notes(data)
    finally:
        shutil.rmtree(data, ignore_errors=True)


for _st in ("exited", "restarting", "created"):
    _said, d, _left = journal_start(_st)
    check(f"F9 P09: the journal, both names, `web` {_st} — `web_old` (the "
          f"original) stays, and the start says so",
          d.where(ORIG) == ["web_old"]
          and _said == en("recovery_new_not_running", name="web @nas",
                          old="web_old"),
          f"said {_said!r}, names {d.state}, notes {_left}")
# The host does not say how `web` is: nothing removed, the note kept for
# the next start.
data = tempfile.mkdtemp(prefix="f9-p9n-")
try:
    _cfg = types.SimpleNamespace(
        inflight_file=os.path.join(data, "update_inflight.json"))
    with open(recovery.inflight_path(_cfg, "nas"), "w",
              encoding="utf-8") as f:
        json.dump({"name": "web", "old_name": "web_old", "host": "nas",
                   "ran": True, "id": ORIG,
                   "ts": __import__("time").time()}, f)
    d = Flaky({("inspect", "web"): "lost"})
    d.state = {"web": ["exited", NEW], "web_old": ["exited", ORIG]}
    _said = start_on(d, data)
    _left = notes(data)
    check("F9 P09: the journal, both names, the host silent about `web` — "
          "nothing removed, the note kept for the next start",
          d.where(ORIG) == ["web_old"] and _left
          and _said == en("recovery_host_unreachable", name="web @nas"),
          f"said {_said!r}, names {d.state}, notes {_left}")
finally:
    shutil.rmtree(data, ignore_errors=True)
_said, d, _left = journal_start("running")
check("F9 P09, other way: the journal, both names, `web` running — the swap "
      "finished: `web_old` removed in silence, as before",
      "web_old" not in d.state and _said == "" and not _left,
      f"said {_said!r}, names {d.state}, notes {_left}")

# F12: one look was not enough. A restart loop reads `running` at most
# looks (measured), so P09 removed the original beside a new `web` that
# did not stay up; and a new `web` that runs with an `unhealthy`
# healthcheck — what the cut-off health wait would have rolled back —
# counted as finished. The start now watches `web` the helper's way.
for _st, _what in (("looping", "in a restart loop as the daemons show "
                    "it (running, its RestartCount and StartedAt new after "
                    "each crash)"),
                   ("sick", "running with an unhealthy healthcheck")):
    _said, d, _left = journal_start(_st)
    check(f"F12: the journal, both names, `web` {_what} — `web_old` (the "
          f"original) stays, and the start says so",
          d.where(ORIG) == ["web_old"]
          and _said == en("recovery_new_not_running", name="web @nas",
                          old="web_old"),
          f"said {_said!r}, names {d.state}, notes {_left}")
# The host refused the look (the link, not a timeout): nothing removed,
# the note kept, as for a look that timed out.
data = tempfile.mkdtemp(prefix="f12-p9r-")
try:
    _cfg = types.SimpleNamespace(
        inflight_file=os.path.join(data, "update_inflight.json"))
    with open(recovery.inflight_path(_cfg, "nas"), "w",
              encoding="utf-8") as f:
        json.dump({"name": "web", "old_name": "web_old", "host": "nas",
                   "ran": True, "id": ORIG,
                   "ts": __import__("time").time()}, f)

    class _Refused(Flaky):
        def run(self, args, timeout=None):
            if (args[:2] == ["inspect", "--format"] and args[-1] == "web"
                    and args[2] in (STAY, "{{.State.Status}}")):
                self.calls.append(("inspect-refused", "web"))
                return R(*dropped(verb="json", target="web"))
            return super().run(args, timeout)
    d = _Refused()
    d.state = {"web": ["running", NEW], "web_old": ["exited", ORIG]}
    _said = start_on(d, data)
    _left = notes(data)
    check("F12: the journal, both names, the look at `web` refused by the "
          "link — nothing removed, the note kept for the next start",
          d.where(ORIG) == ["web_old"] and _left
          and _said == en("recovery_host_unreachable", name="web @nas"),
          f"said {_said!r}, names {d.state}, notes {_left}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# ── A1. A kept original stays kept ─────────────────────────────────────
# Decision of 11.12.2026: an update of `web` that finds a `web_old` which
# is a kept original — a kept note names it (at any age), or the start
# said "both" for it and remembered that (`recovery.said_original`) —
# leaves it where it is, says so with the command to remove it by hand,
# and stops before touching anything. Only a person removes it. Measured
# on 974813e: the start's `recovery_kept_both` drops the note, the next
# update of `web` then ran `rm -f web_old` without a word.
CFG_A1 = lambda data: types.SimpleNamespace(            # noqa: E731
    inflight_file=os.path.join(data, "update_inflight.json"))
RM_HAND = "`web_old @nas`"      # a kept original on another host: no command


def said_both(data):
    """What a start leaves after it said "both there" for web / web_old
    on nas: the marker, no note."""
    recovery._said_both(CFG_A1(data), "nas", "web", "web_old")


def held_check(label, run, data, d):
    _n = len(d.calls)
    _ok, _msg = run(d, data)
    _msg = str(_msg)
    _touched = [k for k in d.calls[_n:] if k[0] in TOUCH]
    check(f"{label}: stopped before touching anything",
          _ok is False and not _touched and d.where(STALE) == ["web_old"]
          and d.runs(ORIG) == ["web"],
          f"ok {_ok}, touched {_touched}, names {sorted(d.state)}, "
          f"msg {_msg!r}")
    check(f"{label}: says the kept original is there and how to remove "
          f"it by hand, once",
          "`web_old`" in _msg and _msg.count(RM_HAND) == 1
          and "docker rm" not in _msg and "# @" not in _msg
          and "rolled back" not in _msg,
          f"msg {_msg!r}")
    return _ok, _msg


for _how, _run in (("an update", update_on),
                   ("a dependent recreate", lambda d, data: (
                       setattr(d, "data", data), dependent_on(d))[1])):
    # the start said both, and nothing is left but the marker
    data = tempfile.mkdtemp(prefix="a1-said-")
    try:
        said_both(data)
        d = Flaky(stale=True)
        held_check(f"{_how}, the start said web and web_old are both "
                   f"there, its note gone", _run, data, d)
        check(f"{_how}: …the marker stays while web_old is there",
              recovery.said_original(CFG_A1(data), "nas", "web") == "web_old")
    finally:
        shutil.rmtree(data, ignore_errors=True)
    # the host does not say what web_old is: it stays too
    data = tempfile.mkdtemp(prefix="a1-said-quiet-")
    try:
        said_both(data)
        d = Flaky({("inspect", "web_old"): "lost"}, stale=True)
        held_check(f"{_how}, the marker, the host quiet about web_old",
                   _run, data, d)
    finally:
        shutil.rmtree(data, ignore_errors=True)
    # a note, any age
    data = tempfile.mkdtemp(prefix="a1-oldnote-")
    try:
        kept_note(data, id=STALE)
        age_kept(data, 30 * recovery.INFLIGHT_TRUST_SECONDS)
        d = Flaky(stale=True)
        held_check(f"{_how}, a kept note thirty days old that names it",
                   _run, data, d)
    finally:
        shutil.rmtree(data, ignore_errors=True)
    # a person removed it: the update goes through, the marker is gone
    data = tempfile.mkdtemp(prefix="a1-removed-")
    try:
        said_both(data)
        d = Flaky()
        _ok, _msg = _run(d, data)
        check(f"{_how}: web_old removed by hand, the update goes through "
              f"and forgets the marker",
              _ok is True
              and recovery.said_original(CFG_A1(data), "nas", "web") == "",
              f"ok {_ok}, msg {str(_msg)!r}, marker "
              f"{recovery.said_original(CFG_A1(data), 'nas', 'web')!r}")
    finally:
        shutil.rmtree(data, ignore_errors=True)
    # the other direction: a leftover nothing points to is cleared as before
    data = tempfile.mkdtemp(prefix="a1-leftover-")
    try:
        d = Flaky(stale=True)
        _ok, _msg = _run(d, data)
        check(f"{_how}: an ordinary leftover web_old (no note, no marker) "
              f"is still cleared and the update goes through",
              _ok is True and d.where(STALE) == []
              and ("rm", "web_old") in d.calls,
              f"ok {_ok}, msg {str(_msg)!r}")
    finally:
        shutil.rmtree(data, ignore_errors=True)
    # a marker for another container or host holds nothing here
    data = tempfile.mkdtemp(prefix="a1-other-")
    try:
        recovery._said_both(CFG_A1(data), "other", "web", "web_old")
        recovery._said_both(CFG_A1(data), "nas", "db", "db_old")
        d = Flaky(stale=True)
        _ok, _msg = _run(d, data)
        check(f"{_how}: a marker for another host, or another container, "
              f"holds nothing", _ok is True and d.where(STALE) == [],
              f"ok {_ok}, msg {str(_msg)!r}")
    finally:
        shutil.rmtree(data, ignore_errors=True)
    # a note whose Id is another container's: cleared as before, any age
    data = tempfile.mkdtemp(prefix="a1-otherid-")
    try:
        kept_note(data, id=ORIG)
        age_kept(data, 30 * recovery.INFLIGHT_TRUST_SECONDS)
        d = Flaky(stale=True)
        _ok, _msg = _run(d, data)
        check(f"{_how}: an old note whose Id is not web_old's holds nothing",
              _ok is True and d.where(STALE) == [], f"ok {_ok}")
    finally:
        shutil.rmtree(data, ignore_errors=True)

# …and the hold itself forgets a marker whose web_old is gone, even where
# nothing else would (the end of an update drops it as well, so that is
# switched off here).
data = tempfile.mkdtemp(prefix="a1-gone-")
try:
    said_both(data)
    d = Flaky()
    update_on(d, data, patch=lambda c: setattr(
        c, "_drop_kept", lambda *a, **k: None))
    check("the hold forgets the marker once the host says web_old is gone",
          recovery.said_original(CFG_A1(data), "nas", "web") == "")
finally:
    shutil.rmtree(data, ignore_errors=True)

# The note's own wording gives the command too.
data = tempfile.mkdtemp(prefix="a1-note-words-")
try:
    kept_note(data, id=STALE)
    d = Flaky(stale=True)
    _ok, _msg = update_on(d, data)
    check("a kept note holds as before and gives the command to remove it "
          "by hand", _ok is False and str(_msg).count(RM_HAND) == 1
          and "docker rm" not in str(_msg)
          and str(_msg).startswith("Not updated:"), f"msg {str(_msg)!r}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# A host journal the start left behind because the host did not answer
# holds the update too (the Status page counts it as kept).
data = tempfile.mkdtemp(prefix="a1-journal-")
try:
    _cfg = CFG_A1(data)
    with open(recovery.inflight_path(_cfg, "nas"), "w",
              encoding="utf-8") as f:
        json.dump({"name": "web", "old_name": "web_old", "host": "nas",
                   "id": STALE, "ts": __import__("time").time()}, f)
    d = Flaky(stale=True)
    held_check("an update, the host's journal names web_old", update_on,
               data, d)
    check("…and the journal is still there",
          os.path.exists(recovery.inflight_path(_cfg, "nas")))
    # a journal for another container does not hold this one
    with open(recovery.inflight_path(_cfg, "nas"), "w",
              encoding="utf-8") as f:
        json.dump({"name": "db", "old_name": "web_old", "host": "nas",
                   "id": STALE, "ts": __import__("time").time()}, f)
    d = Flaky(stale=True)
    _ok, _msg = update_on(d, data)
    check("…a journal of another container does not", _ok is True,
          f"ok {_ok}, msg {str(_msg)!r}")
finally:
    shutil.rmtree(data, ignore_errors=True)

# Every language says it, with the same placeholders as English.
import re                                                   # noqa: E402
_langs = sorted(f[:-5] for f in os.listdir(os.path.join(APP, "lang"))
                if f.endswith(".json"))
for key in ("recovery_restored_not_started",
            "recovery_restored_start_unanswered",
            "recovery_rollback_unfinished",
            "recovery_restore_unanswered",
            "recovery_old_beside",
            "recovery_kept_running_beside",
            "recovery_new_not_running",
            "update_note_unwritable",
            "upd_kept_original",
            "upd_kept_rm_hint"):
    _en = json.load(open(os.path.join(APP, "lang", "en.json"),
                         encoding="utf-8")).get(key, "")
    _want = sorted(re.findall(r"\{\w+\}", _en))
    _bad = []
    for lang in _langs:
        s = json.load(open(os.path.join(APP, "lang", f"{lang}.json"),
                           encoding="utf-8")).get(key)
        if not s or sorted(re.findall(r"\{\w+\}", s)) != _want:
            _bad.append(lang)
    check(f"{key} in all {len(_langs)} languages, placeholders as in "
          f"English", _en and not _bad, f"missing or off: {_bad}")

# The container's name in backticks, `{old}` too, in every recovery text
# (pre-tag audit of 3.0, P16): bare, a name with one underscore gave an
# even count of underscores in the texts that name it twice, and
# Telegram's Markdown read the stretch between them as italics — the
# name the user is told to rename came out changed.
_bare = []
for lang in _langs:
    _d = json.load(open(os.path.join(APP, "lang", f"{lang}.json"),
                        encoding="utf-8"))
    for key, s in _d.items():
        if key.startswith("recovery_") and re.search(
                r"(?<!`)\{(name|old)\}(?!`)", s):
            _bare.append(f"{lang}:{key}")
check(f"F9 P16: every recovery text in all {len(_langs)} languages puts "
      f"{{name}} and {{old}} in backticks", not _bare,
      f"bare in {_bare[:8]}{' …' if len(_bare) > 8 else ''}")
_said = en("recovery_kept_both", name="paperless_ngx", old="paperless_ngx_old")
_outside = re.sub(r"`[^`]*`", "", _said)
check("F9 P16: …so a name with underscores is never outside a code span "
      "(recovery_kept_both for paperless_ngx)", "_" not in _outside,
      repr(_said))

print()
failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
