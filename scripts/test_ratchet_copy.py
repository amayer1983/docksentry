#!/usr/bin/env python3
"""The mutation ratchet copies the program, not my local files, and
cleans up after itself.

`test_guard_mutations.py` breaks things in a copy of the tree. The copy
used to take everything but `.git` and caches, local notes, backups,
worktrees and the dev compose file with its real credentials included.
And it removed only `…/repo` afterwards, never the `guardmut-*`
directory around it. Counted in /tmp on 18.11.2026: 68 empty
`guardmut-*` directories and 8 full copies left by interrupted runs, 7
of them with the dev compose file inside.

Now the copy is what git counts as the program: tracked files plus new
ones no ignore rule covers. Driven through the real `main()` of the
ratchet, on a fake git checkout in a scratch directory, with `GUARDED`
and `UNGUARDED` emptied so only the copy, the control mutation and the
cleanup run. Both ignore mechanisms are tried, `.gitignore` and
`.git/info/exclude`. The counter-direction: a procedure written but not
committed yet has to arrive, or the ratchet would test the last commit
instead of the tree in front of it. The temp directory is a private
one, so "nothing is left" is measured, not assumed.
"""

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import test_guard_mutations as g  # noqa: E402

# Four copies at once, whatever this machine has, so the checks on the
# pool below mean the same on a one-CPU runner.
os.environ["SUITE_JOBS"] = "4"

checks = {}

_scratch = tempfile.mkdtemp(prefix="ds-ratchet-copy-")
_root = os.path.join(_scratch, "root")
_tmp = os.path.join(_scratch, "tmp")
os.makedirs(_tmp)

_TRACKED = {
    # what the control mutation in main() needs to run
    "app/hostcheck.py": "def _gone(text):\n    return text\n",
    "scripts/test_hostcheck.py": "print('  ✅ fine')\nprint('PASS')\n",
    "docs/updates.md": "x\n",
    "docker-compose.yml": "services: {}\n",
    ".gitignore": "secret-compose.yml\nreports/\n",
    "app/gone.py": "x = 1\n",          # deleted from the work tree below
}
_NEW = {"scripts/test_not_committed_yet.py": "print('PASS')\n"}
_LOCAL = {
    "secret-compose.yml": "TELEGRAM_BOT_TOKEN: secret\n",
    "reports/r.txt": "x\n",
    "my-notes.md": "x\n",                # in .git/info/exclude
    "app/__pycache__/hostcheck.cpython-312.pyc": "x",
}
_FILES = {**_TRACKED, **_NEW, **_LOCAL}


def _write(rel, text):
    p = os.path.join(_root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)


def _git(*args):
    subprocess.run(["git", "-C", _root, *args], check=True,
                   capture_output=True)


os.makedirs(_root)
_git("init", "-q")
for rel, text in _TRACKED.items():
    _write(rel, text)
_git("add", "-A")
_git("-c", "user.name=t", "-c", "user.email=t@example.org",
     "commit", "-q", "-m", "fixture")
os.remove(os.path.join(_root, "app/gone.py"))
with open(os.path.join(_root, ".git/info/exclude"), "a",
          encoding="utf-8") as f:
    f.write("my-notes.md\n")
for rel, text in {**_NEW, **_LOCAL}.items():
    _write(rel, text)

_seen = {}
_real_red = g._red


def _red_and_look(tree, procedure, timeout=240):
    """The real `_red`, plus a note of what the copy holds right then."""
    if not _seen:
        _seen.update({rel: os.path.exists(os.path.join(tree, rel))
                      for rel in _FILES})
        _seen["<tree>"] = tree
    return _real_red(tree, procedure, timeout)


_saved = (g.ROOT, g.GUARDED, g.UNGUARDED, g._red, tempfile.tempdir)
_saved_root = g.ROOT
g.ROOT, g.GUARDED, g.UNGUARDED, g._red = _root, [], [], _red_and_look
tempfile.tempdir = _tmp
_out = io.StringIO()
try:
    with contextlib.redirect_stdout(_out):
        _rc = g.main()
except Exception as e:                                    # noqa: BLE001
    _rc = None
    print(f"      → main() raised: {e!r}")
finally:
    g.ROOT, g.GUARDED, g.UNGUARDED, g._red, tempfile.tempdir = _saved

checks["the ratchet ran on the fake tree and came back green"] = _rc == 0
if _rc != 0:
    print("      → it said: " + " | ".join(_out.getvalue().splitlines()[-6:]))

for rel in ("app/hostcheck.py", "docs/updates.md", "docker-compose.yml",
            "scripts/test_not_committed_yet.py"):
    checks[f"the copy has {rel}"] = _seen.get(rel) is True
for rel in ("secret-compose.yml", "reports/r.txt", "my-notes.md",
            "app/__pycache__/hostcheck.cpython-312.pyc", "app/gone.py"):
    checks[f"…and not {rel}"] = _seen.get(rel) is False

_left = sorted(os.listdir(_tmp))
checks["nothing of the copy is left in the temp directory afterwards"] = (
    bool(_seen) and _left == [])
if _left:
    print(f"      → left behind: {_left}")

# ── side by side (T7) ────────────────────────────────────────────────
# The ratchet judges its entries on a pool, one copy per worker. Two
# entries here, and a `_red` that stands in for running the procedure
# (the procedure is not what is under test, the scheduling is): it
# notes how many calls are in flight and waits up to two seconds for a
# second one. A mutation is red, the untouched copy and the control
# green, read from the copy itself, so the verdicts are real; only the
# two mutated runs wait.
_flight = {"now": 0, "most": 0}
_cv = threading.Condition()


def _red_side_by_side(tree, procedure, timeout=240):
    with open(os.path.join(tree, "app", "hostcheck.py"),
              encoding="utf-8") as f:
        red = "# m" in f.read()
    if not red:
        return False                      # the baseline and the control
    with _cv:
        _flight["now"] += 1
        _flight["most"] = max(_flight["most"], _flight["now"])
        _cv.notify_all()
        _cv.wait_for(lambda: _flight["now"] >= 2, timeout=2.0)
        _flight["now"] -= 1
    return True


_two = [("one", "app/hostcheck.py", "def _gone(text):",
         "def _gone(text):  # m1", "test_hostcheck.py"),
        ("two", "app/hostcheck.py", "    return text\n",
         "    return text  # m2\n", "test_hostcheck.py")]
_saved = (g.GUARDED, g.UNGUARDED, g._red, tempfile.tempdir, dict(g._BASE))
g.GUARDED, g.UNGUARDED, g._red = _two, [], _red_side_by_side
g.ROOT, tempfile.tempdir = _root, _tmp
g._BASE.clear()
_out2 = io.StringIO()
try:
    with contextlib.redirect_stdout(_out2):
        _rc2 = g.main()
except Exception as e:                                    # noqa: BLE001
    _rc2 = None
    print(f"      → main() raised: {e!r}")
finally:
    g.GUARDED, g.UNGUARDED, g._red, tempfile.tempdir = _saved[:4]
    g.ROOT = _saved_root
    g._BASE.clear()
    g._BASE.update(_saved[4])
checks["two entries are judged side by side, each in a copy of its own"] = (
    _rc2 == 0 and _flight["most"] >= 2)
if _rc2 != 0 or _flight["most"] < 2:
    print(f"      → rc {_rc2}, at most {_flight['most']} at once: "
          + " | ".join(_out2.getvalue().splitlines()[-4:]))
_left = sorted(os.listdir(_tmp))
checks["…and every copy is gone afterwards, not only the first"] = (
    _left == [])
if _left:
    print(f"      → left behind: {_left}")

# ── interrupted: SIGTERM, SIGHUP, a script that never drops, kill -9 ──
# The copies are 20 MB each; 65 of them sat in /tmp on 23.12.2026, left by
# runs that were stopped from outside. Each case below is a process of its
# own with a private TMPDIR, so what is left behind is counted, not
# assumed. (`_drive` is the real `main()` with a `_red` that only waits,
# and the real `_tree()`.)
import signal  # noqa: E402
import time  # noqa: E402

_PRE = (
    "import sys, time, os\n"
    f"sys.path.insert(0, {HERE!r})\n"
    "import test_guard_mutations as g\n"
    f"g.ROOT = {_root!r}\n")
_MAIN = _PRE + (
    "def red(tree, procedure, timeout=240):\n"
    "    open(os.environ['READY'], 'a').close()\n"
    "    time.sleep(3)\n"
    "    return False\n"
    "g.GUARDED = [('one', 'app/hostcheck.py', 'def _gone(text):',\n"
    "              'def _gone(text):  # m', 'test_hostcheck.py')]\n"
    "g.UNGUARDED, g._red = [], red\n"
    "sys.exit(g.main())\n")
_HOLD = _PRE + (
    "g._tree()\n"
    "open(os.environ['READY'], 'a').close()\n"
    "time.sleep(60)\n")
_ONCE = _PRE + "print(g._tree())\n"
# A mark that names another process: at exit that copy is not mine to take.
_FOREIGN = _PRE + (
    "d = g._tree()\n"
    "open(os.path.join(os.path.dirname(d), '.owner'), 'w').write('1 -\\n')\n")
# Twelve entries on a pool of four, through the real `_red` and a second fake
# checkout whose procedure counts the runs on a mutated copy in a file and
# holds each for two seconds; the baseline and the control pass at once.
_root2 = os.path.join(_scratch, "root2")
shutil.copytree(_root, _root2)
with open(os.path.join(_root2, "scripts", "test_hostcheck.py"), "w",
          encoding="utf-8") as _f:
    _f.write(
        "import os, sys, time\n"
        "if '# m' in open('app/hostcheck.py').read():\n"
        "    open(os.environ['STARTED'], 'a').write('x\\n')\n"
        "    open(os.environ['READY'], 'a').close()\n"
        "    time.sleep(2)\n"
        "    print('FAIL')\n"
        "    sys.exit(1)\n"
        "print('PASS')\n")
_POOL = (
    "import sys\n"
    f"sys.path.insert(0, {HERE!r})\n"
    "import test_guard_mutations as g\n"
    f"g.ROOT = {_root2!r}\n"
    "g.GUARDED = [('p%d' % i, 'app/hostcheck.py', 'def _gone(text):',\n"
    "              'def _gone(text):  # m%d' % i, 'test_hostcheck.py')\n"
    "             for i in range(12)]\n"
    "g.UNGUARDED = []\n"
    "sys.exit(g.main())\n")


def _private():
    d = tempfile.mkdtemp(prefix="ds-ratchet-int-", dir=_scratch)
    return d, os.path.join(d, "ready")


def _spawn(code, tmp, ready):
    env = dict(os.environ, TMPDIR=tmp, READY=ready, SUITE_JOBS="4")
    return subprocess.Popen([sys.executable, "-c", code], env=env,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def _wait_for(path, secs=30):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if os.path.exists(path):
            return True
        time.sleep(0.05)
    return False


def _guardmut(tmp):
    return sorted(n for n in os.listdir(tmp) if n.startswith("guardmut-"))


for _sig in (signal.SIGTERM, signal.SIGHUP):
    _d, _ready = _private()
    _tmp_i = os.path.join(_d, "tmp")
    os.makedirs(_tmp_i)
    _pr = _spawn(_MAIN, _tmp_i, _ready)
    _up = _wait_for(_ready)
    _made = _guardmut(_tmp_i)
    _pr.send_signal(_sig)
    try:
        _rc_i = _pr.wait(timeout=60)
    except subprocess.TimeoutExpired:
        _pr.kill()
        _rc_i = None
    _name = signal.Signals(_sig).name
    checks[f"{_name} during the run: the ratchet's copies are gone"] = (
        _up and bool(_made) and _guardmut(_tmp_i) == [])
    if _guardmut(_tmp_i):
        print(f"      → left behind after {_name}: {_guardmut(_tmp_i)}")
    checks[f"…and it ends with the status of that signal, through its "
           f"finally ({128 + int(_sig)})"] = _rc_i == 128 + int(_sig)

# The pool, not only the main thread: SIGTERM while four copies are being
# judged. What runs finishes, nothing new starts (`_STOPPING`): four of the
# twelve entries began, not all of them, and the ratchet ends with 143.
_d, _ready = _private()
_tmp_i = os.path.join(_d, "tmp")
os.makedirs(_tmp_i)
_started = os.path.join(_d, "started")
_env = dict(os.environ, TMPDIR=_tmp_i, READY=_ready, STARTED=_started,
            SUITE_JOBS="4")
_pr = subprocess.Popen([sys.executable, "-c", _POOL], env=_env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
_up = _wait_for(_ready)
_pr.send_signal(signal.SIGTERM)
try:
    _rc_p = _pr.wait(timeout=90)
except subprocess.TimeoutExpired:
    _pr.kill()
    _rc_p = None
try:
    with open(_started, encoding="utf-8") as f:
        _n_started = len(f.read().split())
except OSError:
    _n_started = -1
checks["SIGTERM while the pool judges: no entry begins after it (at most "
       "the four that were running)"] = _up and 1 <= _n_started <= 4
if not (_up and 1 <= _n_started <= 4):
    print(f"      → {_n_started} of 12 entries began")
checks["…and the copies of all four workers are gone, rc 143"] = (
    _guardmut(_tmp_i) == [] and _rc_p == 128 + int(signal.SIGTERM))

# A script that imports the module and calls `_tree()` and never `_drop`.
_d, _ready = _private()
_tmp_i = os.path.join(_d, "tmp")
os.makedirs(_tmp_i)
_pr = _spawn(_ONCE, _tmp_i, _ready)
_pr.wait(timeout=60)
checks["a script that calls _tree() and never drops it leaves nothing at "
       "its exit"] = _guardmut(_tmp_i) == []

# kill -9 cannot be caught: the next _tree() of another process takes the
# copy away, on the mark of the process that made it.
_d, _ready = _private()
_tmp_i = os.path.join(_d, "tmp")
os.makedirs(_tmp_i)
_pr = _spawn(_HOLD, _tmp_i, _ready)
_up = _wait_for(_ready)
_pr.send_signal(signal.SIGKILL)
_pr.wait(timeout=30)
_killed = _guardmut(_tmp_i)
checks["kill -9 leaves its copy, as nothing can catch it"] = (
    _up and len(_killed) == 1)


def _stat_start(pid):
    with open(f"/proc/{pid}/stat", "rb") as f:
        return f.read().decode("utf-8", "replace").rsplit(")", 1)[1].split()[19]


def _fake_copy(name, mark):
    path = os.path.join(_tmp_i, name)
    os.makedirs(os.path.join(path, "repo", "app"))
    with open(os.path.join(path, "repo", "app", "x.py"), "w") as f:
        f.write("x = 1\n")
    if mark is not None:
        with open(os.path.join(path, ".owner"), "w") as f:
            f.write(mark + "\n")
    return path


_me = os.getpid()
_alive = _fake_copy("guardmut-alive", f"{_me} {_stat_start(_me)}")
_other = subprocess.Popen(["sleep", "60"])
_other_mark = f"{_other.pid} {_stat_start(_other.pid)}"
_other_live = _fake_copy("guardmut-another-run", _other_mark)
_reused = _fake_copy("guardmut-pid-reused", f"{_me} 1")
_nomark = _fake_copy("guardmut-no-mark", None)
_junk = _fake_copy("guardmut-unreadable", "not a mark")
_done = subprocess.Popen(["true"])
_done.wait()
_stranger = _fake_copy("somebody-elses-dir", f"{_done.pid} 1")
_pr = _spawn(_ONCE, _tmp_i, _ready)
_pr.wait(timeout=60)
_left = _guardmut(_tmp_i)
checks["the next _tree() takes the copy of a killed run away (its mark "
       "names a pid that is gone)"] = _killed[0] not in _left
checks["…and the copy whose pid lives on under another start time (a "
       "reused pid)"] = "guardmut-pid-reused" not in _left
checks["…other way: not one whose owner lives (this process)"] = (
    "guardmut-alive" in _left)
checks["…other way: not one of another run that is still going"] = (
    "guardmut-another-run" in _left)
checks["…other way: not one without a mark (the old ones stay)"] = (
    "guardmut-no-mark" in _left)
checks["…other way: not one whose mark cannot be read"] = (
    "guardmut-unreadable" in _left)
checks["…and the new copy of that script is gone at its exit as well"] = (
    sorted(_left) == ["guardmut-alive", "guardmut-another-run",
                      "guardmut-no-mark", "guardmut-unreadable"])
checks["…other way: not a directory without the prefix, whatever its "
       "mark says"] = os.path.isdir(_stranger)
_other.kill()
_other.wait()

# At its exit a process takes its own copies away, and only those: a copy
# whose mark names somebody else by then is left.
_d, _ready = _private()
_tmp_i = os.path.join(_d, "tmp")
os.makedirs(_tmp_i)
_pr = _spawn(_FOREIGN, _tmp_i, _ready)
_pr.wait(timeout=60)
checks["a copy whose mark names another process at my exit is not "
       "removed"] = len(_guardmut(_tmp_i)) == 1

shutil.rmtree(_scratch, ignore_errors=True)

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
