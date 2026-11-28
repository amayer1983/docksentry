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

shutil.rmtree(_scratch, ignore_errors=True)

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
