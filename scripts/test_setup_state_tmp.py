#!/usr/bin/env python3
"""Two saves at once do not write the setup state through one temp file.

`_note_setup_state` wrote `<setup_state_file>.tmp`, a name every writer
shares. With two saves at the same moment both opened that one file, and
the `os.replace` of the first took the file the second was still writing.
This procedure drives the real method with `os.replace` recording the
temp file it is handed.

What is held:
* the temp name is not the fixed `<file>.tmp`, and two writes get two
  different names;
* the state still ends up in the file;
* a write that fails leaves no temp file behind in the directory.
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "app"))
import config as config_mod  # noqa: E402

checks = {}


def _cfg(d):
    c = config_mod.Config.__new__(config_mod.Config)
    c.setup_state_file = os.path.join(d, ".setup_state")
    return c


d = tempfile.mkdtemp(prefix="ds-setupstate-")
c = _cfg(d)
seen = []
real_replace = os.replace


def _record(src, dst, *a, **k):
    seen.append(src)
    return real_replace(src, dst, *a, **k)


os.replace = _record
try:
    c._note_setup_state(True)
    c._note_setup_state(False)
finally:
    os.replace = real_replace

checks["both writes went through a temp file"] = len(seen) == 2
checks["the temp name is not the fixed <file>.tmp"] = all(
    s != c.setup_state_file + ".tmp" for s in seen) and bool(seen)
checks["two writes do not share a temp name"] = (
    len(seen) == 2 and seen[0] != seen[1])
checks["the temp file sits beside the state file"] = all(
    os.path.dirname(s) == d for s in seen)
checks["the last write is what the file says"] = (
    open(c.setup_state_file).read().strip() == "open")
checks["nothing is left beside the state file"] = (
    sorted(os.listdir(d)) == [".setup_state"])

d2 = tempfile.mkdtemp(prefix="ds-setupstate-")
c2 = _cfg(d2)


def _boom(src, dst, *a, **k):
    raise OSError("disk went away")


os.replace = _boom
try:
    c2._note_setup_state(True)
finally:
    os.replace = real_replace
checks["a failed write leaves no temp file behind"] = os.listdir(d2) == []

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
