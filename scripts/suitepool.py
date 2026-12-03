"""How the suite runs procedures side by side, and which ones it may not.

`verify.py` ran 255 procedures one after the other, and so did the
ratchet with its 1300 mutations: 40 minutes for a full run on a
four-core machine on 27.11.2026, of which the ratchet alone was 36. Both
now run them on a pool as wide as the machine, and the same procedure
can run twice at once: in the tree and in a ratchet copy, or in two
copies. So a procedure keeps what it writes in a directory of its own
(`tempfile.mkdtemp`), never at a fixed path: two did, under /tmp, and
with two runs side by side one deleted the other's file in 12 of 60
pairs (test_backup_channels) and 38 of 100 (test_selfrestart_decoupled).

The exception is a procedure that drives the real container runtime
through `livefixture`. Those keep to themselves: they start containers,
pull images and wait on the daemon, and two of them at once compete for
the same daemon in ways no per-run name settles. They run one at a time,
under a lock file that `verify.py` and the ratchet share, so a live
procedure the ratchet runs in its copy never overlaps one that
`verify.py` runs in the tree.

Every procedure `run` starts gets a temp directory of its own (TMPDIR,
TEMP and TMP point into it), and the directory goes once the procedure
is done. Procedures made their directories and left them: on 03.12.2026
/tmp held 6.9 million of them, the root filesystem was out of inodes
with 90 GB free, and the ratchet, which runs ~2800 procedures a pass,
scored 2455 entries "[cannot run]" because its copies failed with
ENOSPC. What a procedure left behind is counted before it goes, so
`verify.py` can name the ones that leak.

Not a `test_*.py` file on purpose, so `verify.py` does not run it as a
procedure.
"""

import contextlib
import fcntl
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

#: What marks a procedure that drives the runtime: it imports the live
#: fixture at the top level. Read from the file, not kept as a list, so a
#: new live procedure is serial the day it is written.
_LIVE = re.compile(r"^import livefixture\b", re.M)

#: The machine's temp directory, handed down to every procedure `run`
#: starts. Their own TMPDIR is a directory of their own, so a runner
#: inside one (the ratchet under `verify.py`, `collect` inside
#: test_suite_runner) learns the machine's from this variable.
MACHINE_TMP_ENV = "DS_SUITE_MACHINE_TMP"
MACHINE_TMP = os.environ.get(MACHINE_TMP_ENV) or tempfile.gettempdir()

#: One lock for every runner on this machine, in the machine's temp
#: directory, not in a procedure's own. Fixed at import: a caller that
#: points `tempfile.tempdir` somewhere else for its own reasons
#: (`test_ratchet_copy.py` does) must not end up holding a different lock.
LOCK = os.path.join(MACHINE_TMP, "docksentry-suite-live.lock")


def jobs():
    """How many procedures run at once: the CPUs this process may use.

    `SUITE_JOBS` overrides it; `SUITE_JOBS=1` is the old serial run.
    """
    want = os.environ.get("SUITE_JOBS", "").strip()
    if want.isdigit() and int(want) > 0:
        return int(want)
    try:
        return max(1, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        return max(1, os.cpu_count() or 1)


def live(path):
    """Does the procedure at `path` drive the real container runtime?"""
    try:
        with open(path, encoding="utf-8") as f:
            return bool(_LIVE.search(f.read()))
    except OSError:
        return False


@contextlib.contextmanager
def alone(path):
    """Hold the live lock around a live procedure; nothing for the rest."""
    if not live(path):
        yield
        return
    fd = os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o666)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)                      # closing releases the flock


_ran = threading.local()


def _left(own):
    """What a procedure left in its temp directory: the names directly in
    it, sorted. A directory with a thousand files is one name here; it is
    the directories nobody removes that fill /tmp."""
    try:
        return sorted(os.listdir(own))
    except OSError:
        return []


def run(path, argv, **kw):
    """`subprocess.run(argv, **kw)` for the procedure at `path`, alone if
    it is live, in a temp directory of its own that is removed afterwards
    (what was left in it is `left_behind`). A timeout starts once the
    lock is held, so waiting for another live procedure does not count
    against it, and neither does the time `ran_for` reports."""
    own = tempfile.mkdtemp(prefix="dsr")
    env = dict(kw.pop("env", None) or os.environ)
    env.update(TMPDIR=own, TEMP=own, TMP=own)
    env[MACHINE_TMP_ENV] = MACHINE_TMP
    _ran.left = []
    try:
        with alone(path):
            t0 = time.monotonic()
            try:
                return subprocess.run(argv, env=env, **kw)
            finally:
                _ran.secs = time.monotonic() - t0
    finally:
        _ran.left = _left(own)
        shutil.rmtree(own, ignore_errors=True)


def ran_for():
    """How long the last `run` in this thread took, from the moment it
    held the lock: the procedure's own time, not the wait for another."""
    return getattr(_ran, "secs", 0.0)


def left_behind():
    """What the last `run` in this thread left in its temp directory, by
    name, before it was removed. Empty for a procedure that tidied up."""
    return list(getattr(_ran, "left", []))


def each(fn, items, *, workers=None, first=(), lane=None):
    """`[fn(x) for x in items]`, run on a pool, results in item order.

    Items for which `lane(item)` is true go on a lane of their own, one
    after the other: `verify.py` puts the live procedures there, so they
    wait for each other on it instead of each holding a pool slot while
    it waits for the lock. `first` names items to start before the rest:
    the longest one, so it is not the last to begin.
    """
    items = list(items)
    workers = workers or jobs()
    if workers <= 1 or len(items) <= 1:
        return [fn(x) for x in items]
    out = [None] * len(items)
    laned = [i for i, x in enumerate(items) if lane is not None and lane(x)]
    skip = set(laned)
    rest = ([i for i, x in enumerate(items) if x in first and i not in skip]
            + [i for i, x in enumerate(items)
               if x not in first and i not in skip])

    def one(i):
        out[i] = fn(items[i])

    def in_lane():
        for i in laned:
            one(i)

    with ThreadPoolExecutor(max_workers=workers + (1 if laned else 0)) as ex:
        futures = [ex.submit(in_lane)] if laned else []
        futures += [ex.submit(one, i) for i in rest]
        for f in futures:
            f.result()
    return out
