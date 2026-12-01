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
import update_checker                                       # noqa: E402
import weekly_report                                        # noqa: E402
from i18n import get_translator                             # noqa: E402
from update_checker import UpdateChecker                    # noqa: E402

checks = {}
en = get_translator("en")


def check(label, ok, why=""):
    checks[label] = bool(ok)
    if not ok and why:
        print(f"      → {label}: {why}")


def R(rc=0, out="", err=""):
    return types.SimpleNamespace(returncode=rc, stdout=out, stderr=err)


ORIG, STALE, NEW = "id-web-original", "id-web-earlier", "id-web-new"


class Flaky:
    """nas over a flapping link. `cuts` maps a call — (verb, target) —
    to how it times out, once: "lost" (it never reached the daemon) or
    "reply" (the daemon did it, the answer was lost). Every other call
    answers. `refuse` holds calls the daemon refuses once (rc 1);
    `refuse_err` maps a call to the (rc, stderr) its refusal comes back
    with instead, such as a link that failed fast."""
    name = "nas"

    def __init__(self, cuts=None, stale=False, refuse=(), refuse_err=None):
        self.cuts = dict(cuts or {})
        self.refuse = set(refuse)
        self.refuse_err = dict(refuse_err or {})
        self.state = {"web": ["running", ORIG]}
        if stale:
            self.state["web_old"] = ["exited", STALE]
        self.calls = []

    def _do(self, verb, target, act):
        self.calls.append((verb, target))
        how = self.cuts.pop((verb, target), None)
        if how == "lost":
            raise subprocess.TimeoutExpired(
                ["docker", "-H", "ssh://nas", verb, target], 30)
        if how == "reply255":
            # It went through and the link dropped before the answer: ssh
            # exits 255 instead of raising a timeout.
            act()
            return R(255, "", "Connection to nas closed by remote host.")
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
        return self._do("kill", n, lambda: self._set(n, "exited"))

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
                    return R(0, "true\n" if s == "running" else "false\n")
                if fmt == "{{.State.ExitCode}}":
                    return R(0, "0\n")
                if fmt == "{{.Id}}":
                    return R(0, cid + "\n")
                return R(0, "\n")
            return self._do("inspect", target, act)
        if verb == "inspect":
            def act():
                s, cid = self.state["web"]
                return R(0, json.dumps([{
                    "Id": cid, "Name": "/web",
                    "State": {"Running": s == "running"},
                    "Config": {"Image": "nginx:1.25", "Env": [],
                               "Labels": {}},
                    "HostConfig": {"RestartPolicy": {"Name": "no"},
                                   "Binds": [], "PortBindings": {}},
                    "Mounts": []}]))
            return self._do("inspect-json", target, act)
        return self._do(verb, target, lambda: R())

    # What is there, by Id.
    def where(self, cid):
        return [n for n, (s, i) in self.state.items() if i == cid]

    def runs(self, cid):
        return [n for n, (s, i) in self.state.items()
                if i == cid and s == "running"]


def notes(data):
    return sorted(f for f in os.listdir(data) if f.startswith(
        "update_inflight"))


def update_on(d, data, health="healthy"):
    """The real `_update_standalone` of `web` on `d`, notes under
    `data`; `health` is what the new container's health check says."""
    c = UpdateChecker.__new__(UpdateChecker)
    c.config = types.SimpleNamespace(
        docker_stop_timeout=10, container_cli="docker", debug=False,
        inflight_file=os.path.join(data, "update_inflight.json"))
    c._backend = d
    for n in ("_debug", "_trace", "_save_history",
              "_attach_extra_networks"):
        setattr(c, n, lambda *a, **k: None)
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


PROMISE = "a restart of Docksentry within a day looks again"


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
    "recovery_stale": lambda c: c["then_where"] == ["web_old"],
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


def cell(cuts, stale=False, health="healthy", refuse=(), refuse_err=None):
    data = tempfile.mkdtemp(prefix="f7-cell-")
    try:
        d = Flaky(cuts, stale=stale, refuse=refuse, refuse_err=refuse_err)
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
for call_label, call in CALLS:
    # The start also refused outright: "rolled back" was said whatever
    # the start answered.
    hows = (("lost", "reply", "refused") if call == ("start", "web")
            else ("lost", "reply"))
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
                _rows.append((label, cell(cuts, stale=stale, health=health,
                                          refuse=refuse)))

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
    ("ssh exit 255", 255,
     "ssh: connect to host nas port 22: Connection refused"),
    ("Cannot connect", 1,
     "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
     "Is the docker daemon running?"),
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
         {("rename", "web")}, {("rename", "web"): (255, LINK[1][2])}, {}),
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
         {("inspect", "web")}, {("inspect", "web"): (255, LINK[1][2])},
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
                    refuse_err={("inspect", "web_old"): (255, LINK[1][2])})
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
        (LINK[0][2], 1, None), (LINK[1][2], 255, None),
        (LINK[2][2], 1, None),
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

# ── 3. The restore branch of the start ──────────────────────────────────
# A note, only `web_old` there: the start renames it back and starts it.
# It said "restored and started" without reading the start's answer.
for kept in (False, True):
    for how, key in ((None, "recovery_restored"),
                     ("refused", "recovery_restored_not_started"),
                     ("lost", "recovery_restored_start_unanswered"),
                     ("reply", "recovery_restored_start_unanswered")):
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
            d = Flaky()
            d.state = {"web_old": ["exited", ORIG]}
            if how == "refused":
                d.refuse.add(("start", "web"))
            elif how:
                d.cuts[("start", "web")] = how
            said = start_on(d, data)
            want = en(key, name="web @nas")
            check(f"the start restores `web` from a "
                  f"{'kept note' if kept else 'journal'}, its start "
                  f"{how or 'answered'}: says {key}",
                  said == want and d.where(ORIG) == ["web"],
                  f"said {said!r}, names {sorted(d.state)}")
        finally:
            shutil.rmtree(data, ignore_errors=True)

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

# Every language says it, with the same placeholders as English.
import re                                                   # noqa: E402
_langs = sorted(f[:-5] for f in os.listdir(os.path.join(APP, "lang"))
                if f.endswith(".json"))
for key in ("recovery_restored_not_started",
            "recovery_restored_start_unanswered",
            "recovery_rollback_unfinished"):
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

print()
failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
