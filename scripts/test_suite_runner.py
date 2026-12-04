#!/usr/bin/env python3
"""A failing procedure has to leave something in the run log.

The audit run of 18.11.2026 logged one line for a red procedure,
"FAIL guard_mutations 0 checks", and nothing else. `verify.py` printed
the last lines of a procedure that failed without a check, and this one
had printed none, so whether it was killed or exited on its own could
not be told afterwards. Now the exit code, or the signal, is always
there when there is no check to name.

Driven through the real `run_one` and `collect`, on throwaway
procedures in a temporary directory: one killed by SIGKILL, one that
exits 3 without a word, one that prints a little and exits 1, and one
that passes. The last two are the counter-direction — the note must
come on top of what a procedure said, not instead of it, and a green
procedure gets none.

Since T7 the runner works on a pool, and the middle part holds it to
what that promises: procedures do run side by side, the results still
come back in name order, the live ones never overlap, and both
`verify.py` and the ratchet wait for the live lock when another runner
holds it, while a procedure that is not live does not.

Then the temp directory every procedure gets of its own since
03.12.2026: what a stand-in leaves there is gone after it and named in
the summary, one that tidies up is not named, and a procedure in its own
temp directory still takes the machine's live lock.

The last part is the sentence the runner writes at the top of
VERIFICATION.md. It said "The suite runs locally, not in CI" while
ci.yml ran this very file; it is held against the workflow files here,
so the two cannot drift apart again.
"""

import contextlib
import fcntl
import io
import os
import re
import shutil
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import verify  # noqa: E402
import suitepool  # noqa: E402
import test_guard_mutations as ratchet  # noqa: E402

checks = {}

_d = tempfile.mkdtemp(prefix="ds-runner-")
_PROCS = {
    "test_killed.py": "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n",
    "test_silent_exit.py": "import sys\nsys.exit(3)\n",
    "test_said_a_bit.py": "print('loading the fixture')\nraise SystemExit(1)\n",
    "test_green.py": "print('  ✅ it works')\nprint('PASS')\n",
    # Past the per-procedure timeout, after saying something first.
    "test_slow.py": ("import time\nprint('  ✅ got this far', flush=True)\n"
                     "time.sleep(60)\nprint('PASS')\n"),
}
# Low enough to drive the timeout here, high enough for a bare start-up.
# 3, not 8: the procedure waited for it twice, 16 s a run, and the
# ratchet runs it for every entry that names it.
_saved_timeout = getattr(verify, "PROC_TIMEOUT", None)
verify.PROC_TIMEOUT = 3
try:
    for _n, _src in _PROCS.items():
        with open(os.path.join(_d, _n), "w", encoding="utf-8") as _f:
            _f.write(_src)

    def _tail(name):
        try:
            return verify.run_one(os.path.join(_d, name))
        except Exception as e:                            # noqa: BLE001
            print(f"      → run_one raised on {name}: {e!r}")
            return ("crashed", [], False, False, "")

    st, ck, _sk, _dis, tail = _tail("test_killed.py")
    checks["a procedure killed by a signal is FAIL and names the signal"] = (
        st == "fail" and "SIGKILL" in tail)
    checks["…and says it printed nothing at all"] = "no output" in tail

    st, ck, _sk, _dis, tail = _tail("test_silent_exit.py")
    checks["one that exits 3 without a word shows exit code 3"] = (
        st == "fail" and "exit code 3" in tail)
    if "exit code 3" not in tail:
        print(f"      → tail was {tail!r}")

    st, ck, _sk, _dis, tail = _tail("test_said_a_bit.py")
    checks["what a procedure did print is kept, with the exit code after it"] = (
        st == "fail" and "loading the fixture" in tail
        and "exit code 1" in tail and "no output" not in tail)

    st, ck, _sk, _dis, tail = _tail("test_green.py")
    checks["a green procedure gets no note at all"] = (
        st == "pass" and tail == "" and len(ck) == 1)

    st, ck, _sk, _dis, tail = _tail("test_slow.py")
    checks["one that runs past the timeout is FAIL, not a traceback"] = (
        st == "fail" and "timed out after 3 s" in tail)
    checks["…and keeps what it said before it was killed"] = (
        "got this far" in tail and len(ck) == 1)
    if "timed out" not in tail:
        print(f"      → tail was {tail!r}")

    # And through `collect`, which is what writes the log: the note has
    # to reach the printed lines, not stop inside the return value.
    _saved = verify.SCRIPTS
    verify.SCRIPTS = _d
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            verify.collect()
    except Exception as e:                                # noqa: BLE001
        print(f"      → collect raised: {e!r}")
    finally:
        verify.SCRIPTS = _saved
    _log = buf.getvalue().splitlines()
    _after = lambda name: next(                           # noqa: E731
        (_log[i + 1] for i, l in enumerate(_log[:-1]) if f" {name} " in l
         and "FAIL" in l), "")
    checks["the run log prints the signal under the red line"] = (
        "SIGKILL" in _after("killed"))
    checks["…and the exit code under a silent one"] = (
        "exit code 3" in _after("silent_exit"))
    _slow = next((i for i, l in enumerate(_log)
                  if " slow " in l and "FAIL" in l), None)
    checks["…and the timeout under one that ran too long"] = (
        _slow is not None and any("| timed out after 3 s" in l
                                  for l in _log[_slow + 1:_slow + 4]))
    if "SIGKILL" not in _after("killed"):
        print(f"      → the log was: {_log}")
finally:
    verify.PROC_TIMEOUT = _saved_timeout
    shutil.rmtree(_d, ignore_errors=True)

# ── side by side, and the live ones alone (T7) ──────────────────────
# Since T7 `collect` and the ratchet run procedures on a pool. Driven on
# throwaway procedures again, with the pool 37 wide whatever the
# machine has (37 is no CPU count of any machine I run this on, so it
# can only come from the variable; five, the first pick, is what a
# five-CPU machine reports without it). Two that only pass if they find each other running; two
# "live" ones (they import a stand-in `livefixture`, which is what makes
# a procedure live) that note when they ran; and the lock itself, held
# from here, the way another runner on the machine would hold it.
_p = tempfile.mkdtemp(prefix="ds-pool-")
_marks = os.path.join(_p, "marks")
os.makedirs(_marks)
_STAMP = ("import os, sys, time\n"
          "def stamp(what):\n"
          "    with open(os.path.join(os.environ['DS_POOL_MARKS'],\n"
          "              os.path.basename(sys.argv[0]) + '.' + what), 'w')"
          " as f:\n"
          "        f.write(repr(time.time()))\n")
_MEET = (_STAMP + "stamp('in')\n"
         "end = time.time() + 2.5\n"
         "while time.time() < end and len([n for n in os.listdir("
         "os.environ['DS_POOL_MARKS']) if n.startswith('test_meet_')"
         " and n.endswith('.in')]) < 2:\n"
         "    time.sleep(0.02)\n"
         "met = len([n for n in os.listdir(os.environ['DS_POOL_MARKS'])"
         " if n.startswith('test_meet_') and n.endswith('.in')]) == 2\n"
         "print('  ' + ('✅' if met else '❌') + ' met the other one')\n"
         "print('PASS' if met else 'FAIL')\n"
         "sys.exit(0 if met else 1)\n")
_LIVE = ("import livefixture  # noqa: F401\n" + _STAMP
         + "stamp('start')\ntime.sleep(0.4)\nstamp('end')\n"
         "print('  ✅ ran')\nprint('PASS')\n")
_PLAIN = (_STAMP + "stamp('start')\nprint('  ✅ ran')\nprint('PASS')\n")
_POOL = {"test_meet_a.py": _MEET, "test_meet_b.py": _MEET,
         "test_live_a.py": _LIVE, "test_live_b.py": _LIVE,
         "test_plain.py": _PLAIN, "livefixture.py": "\n"}


def _mark(name, what):
    try:
        with open(os.path.join(_marks, f"{name}.{what}"),
                  encoding="utf-8") as f:
            return float(f.read())
    except (OSError, ValueError):
        return None


def _clear_marks():
    for n in os.listdir(_marks):
        os.unlink(os.path.join(_marks, n))


def _behind_the_lock(run, live, plain):
    """Hold the live lock from here and run `live` and `plain` through
    `run` meanwhile: (live start, plain start, release).

    The lock goes once `plain` has started and a second more has passed,
    not after a fixed second: on a loaded machine the start of a python
    can take longer than that, and the plain one must be seen to start
    while the lock is held. The second after it is the live one's chance
    to start too, if nothing holds it back."""
    _clear_marks()
    fd = os.open(suitepool.LOCK, os.O_CREAT | os.O_RDWR, 0o666)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        ths = [threading.Thread(target=run, args=(x,))
               for x in (live, plain)]
        [t.start() for t in ths]
        end = time.time() + 20
        while (_mark(os.path.basename(plain), "start") is None
               and time.time() < end):
            time.sleep(0.02)
        time.sleep(1.0)
        released = time.time()
    finally:
        os.close(fd)
    [t.join(30) for t in ths]
    return (_mark(os.path.basename(live), "start"),
            _mark(os.path.basename(plain), "start"), released)


# The real lock, before this run points its own runner elsewhere: one
# path for every runner on the machine, the same in two interpreters
# started apart, in the machine's temp directory. A lock per process
# would let verify.py's live lane and the ratchet's run side by side.
# The two start the way verify.py and the ratchet do from a shell: the
# machine's temp directory as TMPDIR, nothing handed down. This one may
# itself run in a temp directory of its own (the pool gives every
# procedure one), so "the machine's" is what the pool handed down.
import subprocess  # noqa: E402
# Read with a fallback, so a runner without them goes red here, not down.
_MT_ENV = getattr(suitepool, "MACHINE_TMP_ENV", "DS_SUITE_MACHINE_TMP")
_MT = getattr(suitepool, "MACHINE_TMP", tempfile.gettempdir())
_ask = ("import sys; sys.path.insert(0, sys.argv[1]); import suitepool; "
        "print(suitepool.LOCK)")
_shell = {k: v for k, v in os.environ.items() if k != _MT_ENV}
_shell.update(TMPDIR=_MT)
_seen = [subprocess.run([sys.executable, "-c", _ask, HERE],
                        capture_output=True, text=True, timeout=30,
                        env=_shell).stdout.strip() for _ in range(2)]
checks["the live lock is one file for every runner on the machine"] = (
    _seen[0] == _seen[1] == suitepool.LOCK
    and os.path.dirname(suitepool.LOCK) == _MT)
if not checks["the live lock is one file for every runner on the machine"]:
    print(f"      → lock paths {_seen!r}, here {suitepool.LOCK!r}")

_saved_env = {k: os.environ.get(k) for k in ("SUITE_JOBS", "DS_POOL_MARKS")}
os.environ["SUITE_JOBS"] = "37"
# A lock file of its own for this run. With the machine's, the real live
# procedures of `verify.py` and the ratchet take it in between and the
# stand-ins here wait behind them: once in three full runs the ratchet
# had this procedure "not green on an untouched copy" (28.11.2026), and
# with a stand-in runner holding the machine's lock 25 s at a time it
# took 103 s instead of 10. The lock is taken in this process, by the
# runner, so pointing it elsewhere moves every taker here with it.
_saved_lock = suitepool.LOCK
suitepool.LOCK = os.path.join(_p, "live.lock")
os.environ["DS_POOL_MARKS"] = _marks
verify.PROC_TIMEOUT = 4
_saved = verify.SCRIPTS
try:
    _pd = os.path.join(_p, "scripts")
    os.makedirs(_pd)
    for _n, _src in _POOL.items():
        with open(os.path.join(_pd, _n), "w", encoding="utf-8") as _f:
            _f.write(_src)

    checks["SUITE_JOBS sets how wide the pool is"] = suitepool.jobs() == 37
    verify.SCRIPTS = _pd
    buf = io.StringIO()
    _res = []
    try:
        with contextlib.redirect_stdout(buf):
            _res = verify.collect()
    except Exception as e:                                # noqa: BLE001
        print(f"      → collect raised: {e!r}")
    _st = {r["file"]: r["status"] for r in _res}
    checks["procedures run side by side: two find each other running"] = (
        _st.get("test_meet_a.py") == "pass"
        and _st.get("test_meet_b.py") == "pass")
    if _st.get("test_meet_a.py") != "pass":
        print(f"      → statuses: {_st}")
    _files = [r["file"] for r in _res]
    checks["…and the results come back in name order, not finishing order"] = (
        len(_files) == 5 and _files == sorted(_files))
    _la = (_mark("test_live_a.py", "start"), _mark("test_live_a.py", "end"))
    _lb = (_mark("test_live_b.py", "start"), _mark("test_live_b.py", "end"))
    checks["two live procedures never run at the same time"] = (
        None not in _la + _lb and (_la[1] <= _lb[0] or _lb[1] <= _la[0]))
    _plain_line = next((l for l in buf.getvalue().splitlines()
                        if " plain " in l), "")
    checks["the run log says how long each procedure took"] = bool(
        re.search(r"\d+\.\d s$", _plain_line))
    if not checks["the run log says how long each procedure took"]:
        print(f"      → the line was {_plain_line!r}")

    # verify.py's own runner, against a lock somebody else holds.
    _ls, _ps, _rel = _behind_the_lock(
        verify.run_one, os.path.join(_pd, "test_live_a.py"),
        os.path.join(_pd, "test_plain.py"))
    checks["verify.py waits for the live lock another runner holds"] = (
        _ls is not None and _ls >= _rel)
    checks["…and a procedure that is not live does not wait for it"] = (
        _ps is not None and _ps < _rel)
    if _ls is None or _ls < _rel or _ps is None or _ps >= _rel:
        print(f"      → live {_ls}, plain {_ps}, released {_rel}")

    # The ratchet's runner, which runs its procedures in a copy.
    _ls, _ps, _rel = _behind_the_lock(
        lambda n: ratchet._red(_p, n), "test_live_a.py", "test_plain.py")
    checks["the ratchet waits for the same lock"] = (
        _ls is not None and _ls >= _rel)
    checks["…and does not wait for it with one that is not live"] = (
        _ps is not None and _ps < _rel)

    # The time in the log is the procedure's own. A live one that waited
    # for the ratchet's live ones did not take that long, and before
    # this the top 20 counted the wait in. `collect` on one live stand-in
    # while the lock is held from here for two seconds: what it logs has
    # to cover the stand-in's own run (its 0.4 s sleep, by its marks) and
    # stay under the time it was kept waiting.
    _clear_marks()
    _one = os.path.join(_p, "one")
    os.makedirs(_one)
    for _n in ("test_live_a.py", "livefixture.py"):
        shutil.copy(os.path.join(_pd, _n), _one)
    verify.SCRIPTS = _one
    _got = []
    fd = os.open(suitepool.LOCK, os.O_CREAT | os.O_RDWR, 0o666)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _asked = time.time()
        _tw = threading.Thread(
            target=lambda: _got.extend(verify.collect(quiet=True)))
        _tw.start()
        time.sleep(2.0)
        _waited = time.time() - _asked
    finally:
        os.close(fd)
    _tw.join(30)
    _secs = _got[0].get("secs") if _got else None
    _s, _e = _mark("test_live_a.py", "start"), _mark("test_live_a.py", "end")
    _own = None if None in (_s, _e) else _e - _s
    checks["the time logged for a live procedure starts once it holds the lock"] = (
        _secs is not None and _own is not None and _own <= _secs < _waited)
    if not checks["the time logged for a live procedure starts once it holds the lock"]:
        print(f"      → logged {_secs}, ran {_own}, waited {_waited:.2f}")
finally:
    verify.SCRIPTS = _saved
    verify.PROC_TIMEOUT = _saved_timeout
    suitepool.LOCK = _saved_lock
    for _k, _v in _saved_env.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v
    shutil.rmtree(_p, ignore_errors=True)

# ── a temp directory of its own for every procedure ─────────────────
# On 03.12.2026 /tmp held 6.9 million directories the procedures had
# made and left, the disk was out of inodes, and the ratchet's copies
# failed with ENOSPC. Since then the pool gives each procedure its own
# temp directory and removes it after, and verify.py names who left
# something there. Driven on two stand-ins in a stand-in "machine" temp
# directory (this process's `tempfile.tempdir`, which is where the pool
# makes the procedure's, and TMPDIR, which is what a procedure would
# get without one of its own): one leaves a directory with a file in
# it, the other removes what it made. Started without the machine's
# temp directory handed down, the way verify.py starts from a shell.
_h = tempfile.mkdtemp(prefix="ds-hyg-")
_m = os.path.join(_h, "machine")
_s = os.path.join(_h, "scripts")
os.makedirs(_m)
os.makedirs(_s)
_STAND = ("import os, shutil, sys, tempfile\n"
          f"sys.path.insert(0, {HERE!r})\n"
          "import suitepool\n"
          "d = tempfile.mkdtemp(prefix='ds-leak-')\n"
          "open(os.path.join(d, 'x'), 'w').write('x')\n"
          "print('TMP ' + tempfile.gettempdir())\n"
          "print('LOCK ' + suitepool.LOCK)\n")
for _n, _tail in (("test_leaky.py", ""),
                  ("test_tidy.py", "shutil.rmtree(d)\n")):
    with open(os.path.join(_s, _n), "w", encoding="utf-8") as _f:
        _f.write(_STAND + _tail + "print('  ✅ ran')\nprint('PASS')\n")
_saved_tmp = tempfile.tempdir
_saved_env = os.environ.get(_MT_ENV)
_saved_tmpdir = os.environ.get("TMPDIR")
_saved = (verify.SCRIPTS, verify.REPORT, sys.argv)
tempfile.tempdir = _m
os.environ.pop(_MT_ENV, None)
os.environ["TMPDIR"] = _m
try:
    _leaky = os.path.join(_s, "test_leaky.py")
    _said, _left = {}, None
    try:
        _r = suitepool.run(_leaky, [sys.executable, _leaky],
                           capture_output=True, text=True, timeout=60)
        _said = dict(l.split(" ", 1) for l in _r.stdout.splitlines()
                     if l.startswith(("TMP ", "LOCK ")))
        _left = getattr(suitepool, "left_behind", lambda: None)()
    except Exception as e:                                # noqa: BLE001
        print(f"      → suitepool.run raised: {e!r}")
    _own = _said.get("TMP", "")
    checks["a procedure the pool runs gets a temp directory of its own"] = (
        _own.startswith(_m + os.sep))
    _there = sorted(os.listdir(_m))
    checks["…and nothing it left there stays after it"] = _there == []
    checks["…and what it left is reported, by name"] = (
        _left is not None and len(_left) == 1
        and _left[0].startswith("ds-leak-"))
    checks["a procedure the pool runs still takes the machine's live lock"] = (
        _said.get("LOCK") == suitepool.LOCK)
    if not _own.startswith(_m + os.sep) or _there or _said.get(
            "LOCK") != suitepool.LOCK:
        print(f"      → said {_said!r}, left in the machine's {_there!r}, "
              f"reported {_left!r}, lock here {suitepool.LOCK!r}")

    # …and keeps the environment it is handed: the ratchet hands it
    # PYTHONDONTWRITEBYTECODE=1, and without it stale .pyc files once
    # certified a cosmetic edit as a caught mutation (delta audit over
    # F14). Handed a variable this process does not have.
    _probe = os.path.join(_s, "test_env_probe.py")
    with open(_probe, "w", encoding="utf-8") as _f:
        _f.write("import os, tempfile\n"
                 "print('ENV ' + os.environ.get('DS_SUITE_ENV_PROBE', '-'))\n"
                 "print('BC ' + os.environ.get('PYTHONDONTWRITEBYTECODE', '-'))\n"
                 "print('TMP ' + tempfile.gettempdir())\n")
    _env = dict(os.environ, DS_SUITE_ENV_PROBE="handed",
                PYTHONDONTWRITEBYTECODE="1")
    _penv = {}
    try:
        _r = suitepool.run(_probe, [sys.executable, _probe], env=_env,
                           capture_output=True, text=True, timeout=60)
        _penv = dict(l.split(" ", 1) for l in _r.stdout.splitlines()
                     if l.startswith(("ENV ", "BC ", "TMP ")))
    except Exception as e:                                # noqa: BLE001
        print(f"      → suitepool.run raised: {e!r}")
    os.unlink(_probe)
    checks["a procedure the pool runs keeps the environment it was handed"] = (
        "DS_SUITE_ENV_PROBE" not in os.environ
        and _penv.get("ENV") == "handed" and _penv.get("BC") == "1"
        and _penv.get("TMP", "").startswith(_m + os.sep))
    if not checks["a procedure the pool runs keeps the environment it was "
                  "handed"]:
        print(f"      → the probe said {_penv!r}")

    # And the run's summary: verify.py itself, on the two stand-ins.
    verify.SCRIPTS = _s
    verify.REPORT = os.path.join(_h, "VERIFICATION.md")
    sys.argv = ["verify.py", "--quiet"]
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            verify.main()
    except Exception as e:                                # noqa: BLE001
        print(f"      → verify.main raised: {e!r}")
    _warn = [l for l in buf.getvalue().splitlines() if "warn:" in l]
    checks["the verify.py summary names the procedure that left something"] = (
        any("test_leaky.py" in l and "ds-leak-" in l for l in _warn))
    checks["…and not the one that removed what it made"] = (
        bool(_warn) and not any("test_tidy.py" in l for l in _warn))
    checks["…and after the whole run the temp directory is empty"] = (
        os.listdir(_m) == [])
    if not checks["the verify.py summary names the procedure that left something"]:
        print(f"      → the summary said {buf.getvalue().splitlines()!r}")
finally:
    tempfile.tempdir = _saved_tmp
    if _saved_env is not None:
        os.environ[_MT_ENV] = _saved_env
    if _saved_tmpdir is None:
        os.environ.pop("TMPDIR", None)
    else:
        os.environ["TMPDIR"] = _saved_tmpdir
    verify.SCRIPTS, verify.REPORT, sys.argv = _saved
    shutil.rmtree(_h, ignore_errors=True)

# ── the sentence at the top of VERIFICATION.md ───────────────────────
_head = verify.render([])
_wf = {n: open(os.path.join(ROOT, ".github", "workflows", n),
               encoding="utf-8").read()
       for n in ("ci.yml", "docker-publish.yml")}
_ci_runs_suite = all("python3 scripts/verify.py" in t for t in _wf.values())
checks["both workflows run the suite (the premise of the report's header)"] = (
    _ci_runs_suite)
checks["…so the report does not say the suite runs only locally"] = (
    "not in CI" not in _head and "runs locally" not in _head)
checks["…and does say a tag on a red tree is not published"] = (
    "not published" in _head)

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
