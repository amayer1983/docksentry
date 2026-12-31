#!/usr/bin/env python3
"""A force-killed container is reported, and compose gets the same grace (#62, @NotRetarded).

When Docksentry recreates a container it stops the old one. If the app
ignores SIGTERM, Docker SIGKILLs it after the grace and it exits 137 — but
`docker stop` returns success either way, so the old code reported a bare
"✅ updated" and the user only learned of the hard-kill from an external
monitor. Now `_stop_container` inspects the old container's exit code and
the recreate result says a force-kill happened; and the compose recreate
passes the same `--timeout` as the standalone path, so a compose container
gets ~60s to stop instead of Compose's 10s default.

The other hard kill is Docksentry's own: a start that finds no stop recorded
says so on every channel. In a crash loop that was one such message per
start, for as long as the loop ran. Now it is said twice, then once as
"this keeps happening", and not again until a start after a clean stop.
Driven through the real `main.main()` with the daemon of
test_selfupdate_one_instance.py stood in (only its definitions run here)
and a clock of this file's own.
"""
import os
import sys
import tempfile
import types

APP = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, APP)
from update_checker import UpdateChecker            # noqa: E402


class _Backend:
    def __init__(self, stop_rc=0, exit_code=0):
        self._stop_rc, self._exit = stop_rc, exit_code
        self.stop_time = None
    def stop(self, name, *, time=None, timeout=None):
        self.stop_time = time
        return types.SimpleNamespace(returncode=self._stop_rc, stdout="", stderr="")
    def run(self, argv, timeout=None):
        if argv[:1] == ["inspect"] and "{{.State.ExitCode}}" in argv:
            return types.SimpleNamespace(returncode=0, stdout=str(self._exit), stderr="")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    def kill(self, name, timeout=None):
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")


def mk(stop_rc=0, exit_code=0, floor=60):
    u = UpdateChecker.__new__(UpdateChecker)
    u.config = types.SimpleNamespace(docker_stop_timeout=floor, debug=False)
    u._debug = lambda m: None
    u._lifecycle_timeout = lambda: 30
    u._backend = _Backend(stop_rc, exit_code)          # `backend` is a property
    return u


checks = {}

# ── _container_exit_code ──────────────────────────────────────────────────
checks["exit_code reads the int"] = mk(exit_code=137)._container_exit_code("x") == 137
checks["exit_code 143 reads 143"] = mk(exit_code=143)._container_exit_code("x") == 143


class _NoValue:
    def run(self, argv, timeout=None):
        return types.SimpleNamespace(returncode=0, stdout="<no value>", stderr="")
_nv = UpdateChecker.__new__(UpdateChecker); _nv._backend = _NoValue()
checks["exit_code '<no value>' → None"] = _nv._container_exit_code("x") is None

# ── _stop_container: 137 → force-killed, everything else → plain stopped ───
ok, detail = mk(exit_code=137)._stop_container("x", inspect_config={"Config": {}})
checks["stop 137 → ok"] = ok is True
checks["stop 137 → says force-killed with the code"] = (
    "force-killed" in detail and "137" in detail)

ok, detail = mk(exit_code=0)._stop_container("x", inspect_config={"Config": {}})
checks["stop 0 → plain 'stopped'"] = ok and detail == "stopped"

ok, detail = mk(exit_code=143)._stop_container("x", inspect_config={"Config": {}})
checks["stop 143 (clean SIGTERM) → plain 'stopped'"] = ok and detail == "stopped"

# ── the force-kill flag is the calling thread's own ──────────────────────
# A /stop by hand stops another container on the same checker from its
# own thread, beside an update. A flag on the checker let that stop clear
# this one's note (or add a false one) between the stop and the read.
import threading  # noqa: E402
u = mk(exit_code=137)
u._stop_container("x", inspect_config={"Config": {}})
mine = u._stop_forced


def _other():
    u._stop_container("y", inspect_config={"Config": {}})   # also 137
    u2 = mk(exit_code=0)
    u._backend = u2._backend
    u._stop_container("z", inspect_config={"Config": {}})   # plain stop
t = threading.Thread(target=_other)
t.start()
t.join()
checks["another thread's plain stop does not clear this thread's "
       "force-kill flag"] = mine is True and u._stop_forced is True
u = mk(exit_code=0)
u._stop_container("x", inspect_config={"Config": {}})
t = threading.Thread(target=lambda: (
    setattr(u, "_backend", mk(exit_code=137)._backend),
    u._stop_container("y", inspect_config={"Config": {}})))
t.start()
t.join()
checks["…and another thread's force-kill does not mark this thread's "
       "plain stop"] = u._stop_forced is False

# ── what a stop lost is the calling thread's own, and so is the note's error ─
# `_stop_lost` is read right after the stop by the update (and by the
# dependents restart); `_note_error` is read by `_note_full` after a
# failed note. Both were plain attributes on the checker: a /stop by hand
# on the same checker could end between the write and the read and the
# update reported the other thread's stop (shown for `_stop_lost`; nothing
# crossing was shown for `_note_error`, it follows the same rule).
import errno  # noqa: E402
import tempfile  # noqa: E402


class _TwoStops:
    """`a` gets no answer from the link (and cannot be looked at), `b`
    stops cleanly."""
    def stop(self, name, *, time=None, timeout=None):
        if name == "a":
            return types.SimpleNamespace(
                returncode=1, stdout="",
                stderr="Cannot connect to the Docker daemon")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    def run(self, argv, timeout=None):
        if "{{.State.Running}}" in argv:
            return types.SimpleNamespace(returncode=1, stdout="", stderr="")
        return types.SimpleNamespace(returncode=0, stdout="0", stderr="")
    def kill(self, name, timeout=None):
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")


def _between(first, second, read):
    """first() runs on thread A, then second() runs on thread B and ends,
    then read() runs on thread A again; returns what A read."""
    went, ended, out = threading.Event(), threading.Event(), []

    def a():
        try:
            first()
        finally:
            went.set()
        ended.wait(10)
        out.append(read())
    ta = threading.Thread(target=a)
    ta.start()
    went.wait(10)
    tb = threading.Thread(target=second)
    tb.start()
    tb.join()
    ended.set()
    ta.join()
    return out[0] if out else "thread A did not get to read"


u = mk()
u._backend = _TwoStops()
alone_ok, _ = u._stop_container("a", inspect_config={"Config": {}})
checks["one thread alone reads the stop it lost"] = (
    alone_ok is False and u._stop_lost is not None)
u._stop_container("b", inspect_config={"Config": {}})
checks["…and its next stop that answered clears it"] = u._stop_lost is None
checks["a checker nobody stopped on has nothing lost (control, green before too)"] = (
    getattr(mk(), "_stop_lost", None) is None)
read = _between(
    lambda: u._stop_container("a", inspect_config={"Config": {}}),
    lambda: u._stop_container("b", inspect_config={"Config": {}}),
    lambda: u._stop_lost)
checks["a stop that answered, on another thread, does not clear what this "
       "thread's stop lost"] = read is not None
u._stop_container("b", inspect_config={"Config": {}})
read = _between(
    lambda: u._stop_container("b", inspect_config={"Config": {}}),
    lambda: u._stop_container("a", inspect_config={"Config": {}}),
    lambda: u._stop_lost)
checks["…and another thread's lost stop does not mark this thread's "
       "stop that answered"] = read is None

_real_mkstemp = tempfile.mkstemp
_full_for = set()


def _mkstemp(*a, **kw):
    if threading.current_thread().name in _full_for:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
    return _real_mkstemp(*a, **kw)


_dir = tempfile.mkdtemp(prefix="hk-note-")
u = mk()
u._inflight_path = lambda: os.path.join(_dir, "update_inflight.json")
tempfile.mkstemp = _mkstemp
try:
    _full_for.add(threading.current_thread().name)
    u._note_unwritable()
    checks["one thread alone reads the full disk its note met"] = (
        u._note_full() is True)
    _full_for.clear()
    u._note_unwritable()
    checks["…and the next note that could be written clears it"] = (
        u._note_full() is False)

    def _as(name, fn):
        def run():
            threading.current_thread().name = name
            fn()
        return run
    _full_for.add("note-a")
    read = _between(_as("note-a", u._note_unwritable),
                    _as("note-b", u._note_unwritable),
                    u._note_full)
    checks["a note that could be written, on another thread, does not "
           "hide the full disk this thread's note met"] = read is True
    _full_for.clear()
    _full_for.add("note-b")
    read = _between(_as("note-a", u._note_unwritable),
                    _as("note-b", u._note_unwritable),
                    u._note_full)
    checks["…and another thread's full disk is not this thread's"] = (
        read is False)
finally:
    tempfile.mkstemp = _real_mkstemp
    shutil_ = __import__("shutil")
    shutil_.rmtree(_dir, ignore_errors=True)

# ── the grace floor is honoured on the standalone stop ────────────────────
u = mk(exit_code=0, floor=60)
u._stop_container("x", inspect_config={"Config": {"StopTimeout": 5}})
checks["standalone stop uses max(StopTimeout, floor) = 60s"] = u.backend.stop_time == 60

# ── source guards: the result note and the compose --timeout ──────────────
src = open(os.path.join(APP, "update_checker.py"), encoding="utf-8").read()
# The note is a translation since B18 (test_update_detail_language
# drives it in all 16); English reads as it always did.
_en = open(os.path.join(APP, "lang", "en.json"), encoding="utf-8").read()
checks["recreate result appends the force-kill note"] = (
    'detail += self._t("upd_forcekilled_note")' in src
    and '"upd_forcekilled_note": " · ⚠️ old container force-killed '
        '(ignored SIGTERM)"' in _en)
checks["compose recreate passes --timeout with the stop grace"] = (
    '"--timeout", str(stop_grace)' in src)
checks["compose stop_grace comes from docker_stop_timeout"] = (
    'stop_grace = int(getattr(self.config, "docker_stop_timeout"' in src)

# ── Docksentry's own hard kill, in a crash loop ───────────────────────────
import json  # noqa: E402

_OI = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                   "test_selfupdate_one_instance.py")
_src = open(_OI, encoding="utf-8").read().split(
    "# ── I am ds_old, ds runs: I step down")[0]
go = {"__name__": "oi_defs", "__file__": _OI}
exec(compile(_src, _OI, "exec"), go)

from i18n import get_translator  # noqa: E402
import version as _version  # noqa: E402

EN = get_translator("en")
PLAIN = EN("startup_hard_kill")
AGAIN = EN("startup_hard_kill_again")
LOG_LINE = "ended without a clean shutdown"
COUNTER = "hard_kill_starts.json"
_T0 = 1_800_000_000.0
NOW = [_T0]
# The clock main.py reads, and nothing else of it.
go["_main"].time = types.SimpleNamespace(
    **{**{k: getattr(go["_main"].time, k) for k in dir(go["_main"].time)
          if not k.startswith("__")}, "time": lambda: NOW[0]})


def put(data, name, obj):
    with open(os.path.join(data, name), "w", encoding="utf-8") as f:
        json.dump(obj, f)


def fresh():
    """A data directory a previous run of this version left."""
    data = tempfile.mkdtemp(prefix="hk-loop-")
    put(data, "version_state.json", {"version": _version.VERSION})
    return data


def boot(data, minute, clean=False):
    """One start of ds at `minute`; returns what it told the channels
    about a hard kill, and its log lines about one."""
    NOW[0] = _T0 + minute * 60
    if clean:
        put(data, "last_exit.json", {"reason": "signal", "signal": "SIGTERM",
                                     "ts": NOW[0], "done": True})
    r = go["start"]("ds", full=True, dir=data)
    if r["error"] is not None:
        print(f"      → start failed: {r['error']}")
    told = []
    for m in r["told"]:
        told += ["plain"] * (PLAIN in m) + ["again"] * (AGAIN in m)
    lines = [ln for ln in r["out"].splitlines() if LOG_LINE in ln]
    return (told if r["error"] is None else ["error"]), len(lines), r


def loop(minutes, data=None):
    data = data or fresh()
    return [boot(data, m)[0] for m in minutes]


P, A, NONE = ["plain"], ["again"], []
checks["the new sentence is a sentence"] = (
    AGAIN != "startup_hard_kill_again" and AGAIN != PLAIN)

d = fresh()
got = [boot(d, m) for m in (0, 5, 20, 22, 23)]
checks["the first two hard-kill starts say the sentence as before"] = (
    [g[0] for g in got[:2]] == [P, P])
checks["the third within 20 minutes says it keeps happening, not the plain "
       "sentence"] = got[2][0] == A
checks["the fourth and fifth say nothing on the channels"] = (
    [g[0] for g in got[3:]] == [NONE, NONE])
checks["…and the log still has its line at every start"] = (
    [g[1] for g in got] == [1, 1, 1, 1, 1])
checks["…nothing on the channels long after the hour either: held until a "
       "clean stop"] = boot(d, 600)[0] == NONE
said, lines, _ = boot(d, 601, clean=True)
checks["a start after a clean stop says no hard kill"] = (
    said == NONE and lines == 0)
checks["…and the next hard-kill start says the plain sentence again"] = (
    boot(d, 602)[0] == P)
checks["…then plain, then 'keeps happening' once more"] = (
    loop((603, 604), d) == [P, A])
d = fresh()
loop((0, 1), d)
boot(d, 2, clean=True)
checks["a clean stop also clears a count that has not held anything yet"] = (
    loop((3, 4), d) == [P, P])

checks["three starts spread over three hours say the plain sentence each "
       "time"] = loop((0, 90, 180)) == [P, P, P]
checks["starts at minute 0, 50, 70 and 80: the one at 80 is the third within "
       "an hour (the hour slides)"] = loop((0, 50, 70, 80)) == [P, P, P, A]
checks["a clock that went back counts nothing from its own future"] = (
    loop((100, 101, 0)) == [P, P, P])

# A counter that cannot be read or written never silences anything.
d = fresh()
os.mkdir(os.path.join(d, COUNTER))
checks["a counter that cannot be read or written: the plain sentence each "
       "time"] = loop((0, 1, 2, 3), d) == [P, P, P, P]

import errno  # noqa: E402

_real = tempfile.mkstemp


def _full(*a, **kw):
    if COUNTER in str(kw.get("prefix", "")) + str(a):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
    return _real(*a, **kw)


for held, what in ((False, "two starts counted"), (True, "the hold set")):
    d = fresh()
    put(d, COUNTER, {"starts": [_T0, _T0 + 60], "held": held})
    tempfile.mkstemp = _full
    try:
        said = loop((2, 3), d)
    finally:
        tempfile.mkstemp = _real
    checks[f"a counter that can be read but not written ({what}): the plain "
           f"sentence each time"] = said == [P, P]

for what, bad in (("not JSON", "{{{"), ("not an object", "[1]"),
                  ("starts that are no times", '{"starts": ["x"]}')):
    d = fresh()
    with open(os.path.join(d, COUNTER), "w", encoding="utf-8") as f:
        f.write(bad)
    checks[f"a damaged counter ({what}): the plain sentence, and counting "
           f"starts over"] = loop((0, 1, 2), d) == [P, P, A]

# A start that dies while it says "this keeps happening" has not said it:
# the hold is set only once the send has returned.
d = fresh()
loop((0, 1), d)
_said = go["Bot"].announce_urgent


def _dies(self, text, skip=()):
    if AGAIN in text:
        raise SystemExit(137)
    _said(self, text, skip)


go["Bot"].announce_urgent = _dies
try:
    boot(d, 2)
finally:
    go["Bot"].announce_urgent = _said
checks["a start killed at that send: the next one says it keeps happening, "
       "and the one after is silent"] = loop((3, 4), d) == [A, NONE]

# `<n>_old`'s unknown exit and a start with no hard kill count nothing.
d = fresh()
os.remove(os.path.join(d, "version_state.json"))
boot(d, 0)
checks["a first-ever start counts nothing"] = (
    loop((1, 2, 3), d) == [P, P, A])


for k, v in checks.items():
    print(("  ✅" if v else "  ❌"), k)
if not all(checks.values()):
    print("FAIL")
    sys.exit(1)
print("PASS")
