#!/usr/bin/env python3
"""No procedure may own a name on the daemon that another run also owns.

Nine procedures drive a real daemon, and until 11.10.2026 every
identifier they created was a constant: `ds_ctf-a-even`, `ds_netns_head`,
`ds_protect_test`, `ds-selftest-pod`, the image tags, and the two ports
12375 and 8791. Each of those files begins by force-removing its names,
so two runs at the same time destroy each other and the loser reports a
defect that is not there.

Measured rather than argued. With a foreign container called
`ds_ctf-a-even` running, the old `test_glob.py` removed it:

    docker run -d --name ds_ctf-a-even alpine sleep 300
    python3 scripts/test_glob.py
    docker inspect ds_ctf-a-even   → Error: No such object

After the change the same container is still there afterwards. That is
the whole of the argument for `livefixture.TAG`.

The second half is the same mistake wearing different clothes: fourteen
`docker run` call sites discarded the return code. On a machine with no
route to a registry the container is simply absent, and the procedure
then reports globbing, stop protection or dependent recreation as
broken — a red pointing at code that is fine, in the one place a reader
has no reason to doubt the measurement. `livefixture.start` makes the
daemon's refusal say so and skips, keeping the verdicts already reached.

So this is the guard that keeps both from coming back. Read as a tree,
because a grep for `--name` is satisfied by a comment and a budget of
"at most N constants" passes with the worst one left in.
"""

import ast
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

#: Arguments after which a *constant* is an identifier on the daemon.
NAMING = ("--name", "--pod", "-t", "--tag")

#: The verbs that make something on a daemon rather than reading it.
MAKING = ("run", "create", "build", "pull", "rename", "tag", "commit")

checks = {}


def _procedures():
    for f in sorted(os.listdir(HERE)):
        if f.startswith("test_") and f.endswith(".py"):
            yield f, open(os.path.join(HERE, f), encoding="utf-8").read()


def _argv_sequences(tree):
    """Every list/tuple literal in the file, as its element nodes."""
    for n in ast.walk(tree):
        if isinstance(n, (ast.List, ast.Tuple)):
            yield n.elts


def _per_run_names(tree):
    """Module-level names whose value derives from `livefixture`.

    `lf.name(...)`, `lf.free_port()`, anything built from `lf.TAG` — and
    transitively, so `STEM = f"ds_ctf{lf.TAG}"` followed by
    `NAMES = [f"{STEM}-a-even"]` counts as per-run.

    This is the half the first version of this file was missing
    entirely. It looked only at bare string literals sitting next to
    `--name`, so against the pre-change `test_glob.py` it flagged two
    of the fifteen fixed names the audit enumerated: the other thirteen
    reached argv through a module constant or an f-string and were
    invisible. An audit reverted the file's own headline example and
    the guard stayed green.
    """
    safe = set()
    for _ in range(4):          # transitive closure, a few rounds is plenty
        before = len(safe)
        for n in ast.walk(tree):
            if not isinstance(n, (ast.Assign, ast.AnnAssign)):
                continue
            targets = (n.targets if isinstance(n, ast.Assign)
                       else [n.target])
            names = [t.id for t in targets if isinstance(t, ast.Name)]
            for t in targets:
                if isinstance(t, (ast.Tuple, ast.List)):
                    names += [e.id for e in t.elts
                              if isinstance(e, ast.Name)]
            if not names or n.value is None:
                continue
            if _derives_from_fixture(n.value, safe):
                safe.update(names)
        if len(safe) == before:
            break
    return safe


def _derives_from_fixture(node, safe):
    """Does this expression get its value from `livefixture`?"""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name) \
                and sub.value.id in ("lf", "livefixture"):
            return True
        if isinstance(sub, ast.Name) and sub.id in safe:
            return True
    return False


def _fixed_module_names(tree, safe):
    """Module-level names bound to a literal, or to a list of literals.

    Only these are reported when they turn up next to a naming flag. A
    local, a loop variable or a function parameter is left alone — this
    is a shape scanner, not a dataflow analysis, and a false red is
    worse than a miss because it teaches people to ignore the guard.
    """
    fixed = set()
    for n in tree.body:
        if not isinstance(n, ast.Assign) or n.value is None:
            continue
        if _derives_from_fixture(n.value, safe):
            continue
        v = n.value
        literal = (isinstance(v, ast.Constant) and isinstance(v.value, str)) \
            or (isinstance(v, (ast.List, ast.Tuple))
                and v.elts
                and all(isinstance(e, ast.Constant)
                        and isinstance(e.value, str) for e in v.elts)) \
            or isinstance(v, ast.JoinedStr)
        if not literal:
            continue
        for tgt in n.targets:
            if isinstance(tgt, ast.Name):
                fixed.add(tgt.id)
            elif isinstance(tgt, (ast.Tuple, ast.List)):
                fixed.update(e.id for e in tgt.elts
                             if isinstance(e, ast.Name))
    return fixed


def _fixed_names(src):
    """`(lineno, flag, value)` for every identifier that is not per-run.

    A value counts as per-run when it derives from `livefixture` —
    directly, through a module constant, or inside an f-string. Anything
    else next to a naming flag is a collision waiting for a second run.
    """
    out = []
    tree = ast.parse(src)
    safe = _per_run_names(tree)
    fixed = _fixed_module_names(tree, safe)
    for elts in _argv_sequences(tree):
        texts = [e.value if isinstance(e, ast.Constant)
                 and isinstance(e.value, str) else None for e in elts]
        if not any(t in MAKING for t in texts if t):
            continue
        for i, t in enumerate(texts):
            if t not in NAMING or i + 1 >= len(elts):
                continue
            nxt = elts[i + 1]
            if _derives_from_fixture(nxt, safe):
                continue
            if isinstance(nxt, ast.Constant) and isinstance(nxt.value, str):
                out.append((nxt.lineno, t, nxt.value))
            elif (isinstance(nxt, ast.Subscript)
                  and isinstance(nxt.value, ast.Name)
                  and nxt.value.id in fixed):
                # `NAMES[0]`, which is how a list of module constants
                # reaches argv.
                out.append((nxt.lineno, t,
                            f"{nxt.value.id}[…] (module constant)"))
            elif isinstance(nxt, ast.Name) and nxt.id in fixed:
                # A module constant holding a literal — which is how
                # thirteen of the fifteen names this guard exists for
                # actually reached argv.
                out.append((nxt.lineno, t, f"{nxt.id} (module constant)"))
            elif isinstance(nxt, ast.JoinedStr) and not any(
                    isinstance(sub, ast.Name) and sub.id not in fixed
                    for sub in ast.walk(nxt)):
                # An f-string built only from literals and module
                # constants. One whose pieces come from somewhere this
                # scanner cannot follow is left alone: a false red is
                # worse than a miss, because it trains people to
                # ignore the guard.
                out.append((nxt.lineno, t, ast.unparse(nxt)))
    return out


def _fixed_ports(src):
    """`(lineno, name)` for a port bound from a constant.

    `livefixture.py` names 12375 and 8791 as part of what `free_port()`
    fixes, and the first version of this guard could not see them at
    all: `NAMING` had no `-p`, and the two were module constants besides.
    Set either one back and the file stayed green.
    """
    out = []
    tree = ast.parse(src)
    safe = _per_run_names(tree)
    # A published port, in any of the shapes argv takes.
    for elts in _argv_sequences(tree):
        texts = [e.value if isinstance(e, ast.Constant)
                 and isinstance(e.value, str) else None for e in elts]
        if not any(t in MAKING for t in texts if t):
            continue
        for i, t in enumerate(texts):
            if t in ("-p", "--publish") and i + 1 < len(elts):
                nxt = elts[i + 1]
                if not _derives_from_fixture(nxt, safe):
                    out.append((nxt.lineno, "published port"))
    # …and a port a test binds itself, which is how the podman procedure
    # reaches its service: `PORT = 8791` with no `-p` anywhere.
    for n in ast.walk(tree):
        if not isinstance(n, ast.Assign):
            continue
        for tgt in n.targets:
            if (isinstance(tgt, ast.Name) and "PORT" in tgt.id.upper()
                    and isinstance(n.value, ast.Constant)
                    and isinstance(n.value.value, int)):
                out.append((n.lineno, tgt.id))
    return out


def _unchecked_runs(src):
    """Call sites that start a container and throw the result away.

    Two shapes, and the second was missing: an expression statement
    where nothing is bound, and an assignment to a name the file never
    reads again — which launders exactly the same defect past a check
    that only looked for the first.
    """
    out = []
    tree = ast.parse(src)
    reads = [n.id for n in ast.walk(tree)
             if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)]

    def _starts_container(call):
        if (isinstance(call.func, ast.Attribute)
                and call.func.attr == "start"
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id in ("lf", "livefixture")):
            # The sanctioned way: it reads the return code itself and
            # turns a refusal into a skip.
            return False
        for seq in call.args:
            if not isinstance(seq, (ast.List, ast.Tuple)):
                continue
            texts = [e.value for e in seq.elts
                     if isinstance(e, ast.Constant)
                     and isinstance(e.value, str)]
            if "run" in texts and any(
                    f in texts for f in ("-d", "--detach", "--rm")):
                return True
        return False

    for n in ast.walk(tree):
        if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call):
            if _starts_container(n.value):
                out.append(n.lineno)
        elif isinstance(n, ast.Assign) and isinstance(n.value, ast.Call):
            if not _starts_container(n.value):
                continue
            bound = [t.id for t in n.targets if isinstance(t, ast.Name)]
            # Bound and never read again is the same as not bound at
            # all, and reads better to a scanner that only checks shape.
            if bound and not any(b in reads for b in bound):
                out.append(n.lineno)
    return out


#: Files allowed a constant: they never reach a daemon, or the constant
#: is namespaced inside something ephemeral. Each one is named, with the
#: reason, because "a few are fine" without a list is how all of them
#: come back.
ALLOWED = {
    # The name lives inside a throwaway dind that this procedure itself
    # created on a per-run port, so it cannot collide with anything.
    "test_remote_transports.py": {"probe"},
    # Writes a fake `docker` onto PATH; nothing reaches a daemon.
    "test_selfupdate_recovery.py": set(),
    # `-t` here is `docker stop -t 3`, a timeout, not a tag.
    "test_podman_live.py": set(),
}

_offenders = {}
_unchecked = {}
_ports = {}
for _file, _src in _procedures():
    if _file == os.path.basename(__file__):
        continue
    _fixed = [(ln, flag, val) for ln, flag, val in _fixed_names(_src)
              if val not in ALLOWED.get(_file, set())
              # A timeout, not a tag: `stop -t 3`, `pull --retry-delay`.
              and not (flag == "-t" and val.isdigit())]
    if _fixed:
        _offenders[_file] = _fixed
    _unchecked_here = _unchecked_runs(_src)
    if _unchecked_here:
        _unchecked[_file] = _unchecked_here
    _ports_here = _fixed_ports(_src)
    if _ports_here:
        _ports[_file] = _ports_here

checks["no procedure creates a daemon object under a fixed name"] = (
    not _offenders)
for _f, _items in _offenders.items():
    for _ln, _flag, _val in _items:
        print(f"      → {_f}:{_ln} creates {_flag} {_val!r} — use "
              f"livefixture.name()")

checks["no procedure binds a daemon port from a constant"] = not _ports
for _f, _items in _ports.items():
    for _ln, _what in _items:
        print(f"      → {_f}:{_ln} fixes {_what} — use livefixture.free_port()")

checks["no procedure starts a container and ignores the result"] = (
    not _unchecked)
for _f, _lines in _unchecked.items():
    print(f"      → {_f}:{_lines} starts a container and discards the "
          f"result — a failed pull then reads as a broken promise")

# ── and the scanner finds the shapes it is for ───────────────────────
# Both checks above pass trivially on a scanner that sees nothing, and
# the first version of this file very nearly was one: it caught an
# inline literal and nothing else, so against the pre-change
# `test_glob.py` it found two of fifteen names, saw neither fixed port,
# and a `_p = subprocess.run(...)` walked straight past it. Each shape
# below is one an audit got through on 11.10.2026.
_all = list(_procedures())
# Against 206 procedures, `> 150` would survive the scanner silently
# dropping fifty files. It tracks the suite instead: every
# `test_*.py` on disk has to come back from `_procedures()`.
_on_disk = {f for f in os.listdir(HERE)
            if f.startswith("test_") and f.endswith(".py")}
checks["the scanner read every procedure on disk"] = (
    {f for f, _s in _all} == _on_disk and len(_on_disk) > 150)

#: (what it is, source, what must be found)
PROBES = [
    ("an inline literal", '''
subprocess.run(["docker", "run", "-d", "--name", "ds_fixed", "alpine"])
''', "names"),
    ("a module constant", '''
NAME = "ds_fixed"
subprocess.run(["docker", "run", "-d", "--name", NAME, "alpine"])
''', "names"),
    ("a list of module constants", '''
NAMES = ["ds_ctf-a-even", "ds_ctf-b-even"]
for n in NAMES:
    subprocess.run(["docker", "run", "-d", "--name", NAMES[0], "alpine"])
''', "names"),
    ("an f-string over a fixed stem", '''
STEM = "ds_ctf"
subprocess.run(["docker", "run", "-d", "--name", f"{STEM}-a-even", "alpine"])
''', "names"),
    ("a published port", '''
subprocess.run(["docker", "run", "-d", "-p", "127.0.0.1:12375:2375", "x"])
''', "ports"),
    ("a port a test binds itself", '''
PORT = 8791
''', "ports"),
    ("a result bound and never read", '''
_p = subprocess.run(["docker", "run", "-d", "--name", "x", "alpine"])
''', "runs"),
    ("a --detach spelling", '''
subprocess.run(["docker", "run", "--detach", "--name", "x", "alpine"])
''', "runs"),
]
_missed = []
for _what, _src, _kind in PROBES:
    _found = {"names": _fixed_names, "ports": _fixed_ports,
              "runs": _unchecked_runs}[_kind](_src)
    if not _found:
        _missed.append(_what)
checks["every shape the audit got through is caught now"] = not _missed
if _missed:
    print(f"      → still invisible: {_missed}")

# The counter-direction, and it is what stops the scanner from being
# tightened into something that flags everything: the shapes the suite
# uses now must come back clean.
CLEAN = [
    ("a per-run name through lf.start", '''
import livefixture as lf
lf.start(["run", "-d", "--name", lf.name("ds_x"), "alpine"])
'''),
    ("a per-run stem in an f-string", '''
import livefixture as lf
STEM = f"ds_ctf{lf.TAG}"
NAMES = [f"{STEM}-a-even"]
lf.start(["run", "-d", "--name", NAMES[0], "alpine"])
'''),
    ("a free port", '''
import livefixture as lf
PORT = lf.free_port()
lf.start(["run", "-d", "-p", f"127.0.0.1:{PORT}:2375", "x"])
'''),
    ("a result that is read", '''
import livefixture as lf
r = subprocess.run(["docker", "run", "-d", "--name", lf.name("x"), "alpine"])
if r.returncode != 0:
    raise SystemExit(0)
'''),
    ("a loop variable the scanner cannot follow", '''
import livefixture as lf
for n in [lf.name("a"), lf.name("b")]:
    lf.start(["run", "-d", "--name", n, "alpine"])
'''),
]
_false = [w for w, src in CLEAN
          if _fixed_names(src) or _fixed_ports(src) or _unchecked_runs(src)]
checks["…and the shapes the suite uses are not flagged"] = not _false
if _false:
    print(f"      → false positives: {_false}")

# ── a daemon-driving procedure must SKIP, not die ───────────────────
# The binary question and the daemon question are not the same, and
# on v2.19.0 nine procedures only asked the second (the list is in
# `livefixture.daemon_available`): `subprocess.run(["docker",
# "info"]).returncode` raises FileNotFoundError when docker is not on
# PATH, so the procedure ended in a traceback with no verdict line.
# `verify.py` scores that as FAIL with 0 checks, and
# `test_guard_mutations.py` as [unrunnable] — every check after the
# crash never ran, and nothing pointed at the missing binary.
#
# Driven, not grepped: two real procedures are run with a PATH that has
# a python but no docker, and have to come back 0 with a SKIP line.
import subprocess as _sp  # noqa: E402
import tempfile as _tf  # noqa: E402

_fakebin = _tf.mkdtemp()
with open(os.path.join(_fakebin, "python3"), "w", encoding="utf-8") as _f:
    _f.write("#!/bin/sh\nexec %s \"$@\"\n" % sys.executable)
os.chmod(os.path.join(_fakebin, "python3"), 0o755)

_HERE = os.path.dirname(os.path.abspath(__file__))


def _without_docker(name):
    """(exit code, first verdict-ish line) with docker off PATH."""
    r = _sp.run([os.path.join(_fakebin, "python3"),
                 os.path.join(_HERE, name)],
                capture_output=True, text=True,
                env={"PATH": _fakebin, "PYTHONDONTWRITEBYTECODE": "1",
                     "HOME": os.environ.get("HOME", "/tmp")})
    out = (r.stdout or "") + (r.stderr or "")
    line = next((ln for ln in out.splitlines()
                 if ln.startswith(("SKIP", "PASS", "FAIL", "Traceback"))), "")
    # Classify rather than quote. `test_guard_mutations._red` decides a
    # procedure "fell over" by looking for the literal phrase
    # "Traceback (most recent call last)" in its output — so echoing a
    # child's crash banner makes THIS procedure look crashed, its
    # verdict gets thrown away, and the entry is scored [unrunnable]
    # instead of as a caught mutation. Which is what happened on the
    # first run of this check: the mutation was caught and reported as
    # unrunnable, because of a diagnostic line. 16.11.2026.
    if line.startswith("Traceback"):
        line = "crashed instead of judging"
    return r.returncode, line


for _proc in ("test_glob.py", "test_protect_stop.py"):
    _rc, _line = _without_docker(_proc)
    checks[f"{_proc} skips when docker is missing, it does not crash"] = (
        _rc == 0 and _line.startswith("SKIP"))
    if _rc != 0 or not _line.startswith("SKIP"):
        print(f"      → rc={_rc} first line: {_line!r}")

# The other kind: procedures that stand in for the daemon and have to
# PASS without one. Six of them asked the real CLI through a path nobody
# had stubbed (the link lookup behind a batch, the image defaults, the
# image id, the settings page's container list) and went red on a
# machine with no docker, while verify.py counts them as offline.
# Measured on 974813e with docker off PATH: 2 red checks, 13 red checks
# and four tracebacks; here they have to come back 0 with PASS.
for _proc in ("test_backup_secrets.py", "test_check_diag.py",
              "test_host_state_wiring.py", "test_image_ref.py",
              "test_self_kill_backstop.py", "test_updating_label.py"):
    _rc, _line = _without_docker(_proc)
    checks[f"{_proc} passes with docker off PATH, it does not need one"] = (
        _rc == 0 and _line.startswith("PASS"))
    if _rc != 0 or not _line.startswith("PASS"):
        print(f"      → rc={_rc} first line: {_line!r}")

# The counter-direction. Without it a procedure that always skipped —
# or a `daemon_available` hardwired to False — would pass the two above,
# and the suite would be green because it measures nothing. Asked
# against an independent probe rather than against itself.
import shutil as _sh  # noqa: E402
import livefixture as _lf  # noqa: E402

if _sh.which("docker"):
    _probe = _sp.run(["docker", "info"], capture_output=True).returncode == 0
    checks["…and it agrees with a plain `docker info` when one is here"] = (
        _lf.daemon_available() is _probe)
# Caught here on purpose. "without raising" is the whole claim, so if
# it DOES raise the answer is a red check — never a traceback. A
# procedure that crashes prints no verdict line, and the mutation
# ratchet reads a missing verdict as "unrunnable", not as a catch:
# the promise would look guarded while nothing held it.
try:
    _no_cli = (
        _lf.daemon_available("definitely-not-a-container-cli") is False)
except OSError:
    _no_cli = False
checks["a CLI that does not exist answers False, without raising"] = _no_cli

# ── what a live procedure leaves behind ──────────────────────────────
# `docker rm -f` without `-v` leaves the anonymous volumes of the
# container behind, and a container that was killed with -9 while it
# held `--restart always` comes back at every daemon start for days.
# Both were found in the beta.3 audit (a killed test_trust_running
# crash-looped on a machine for days). So: every live procedure removes
# with `-v`, none asks the daemon for an unbounded restart, and what a
# run did not remove itself is removed by the next run - but only what
# carries this fixture's label with the pid of a run that no longer
# lives, never anything else.
import json as _json  # noqa: E402
import re as _re  # noqa: E402
import signal as _signal  # noqa: E402

_FAKE = r'''#!/usr/bin/env python3
import json, os, sys
st_path = os.environ["FAKE_STATE"]
st = json.load(open(st_path))
a = sys.argv[1:]
st["calls"].append(a)
out = ""
rc = 0
if a[:1] == ["run"] or a[:1] == ["create"]:
    labels, name, i = {}, None, 1
    while i < len(a):
        if a[i] == "--label":
            k, _, v = a[i + 1].partition("=")
            labels[k] = v
            i += 2
        elif a[i] == "--name":
            name = a[i + 1]
            i += 2
        else:
            i += 1
    st["c"][name] = labels
    out = name
elif a[:2] == ["ps", "-aq"]:
    want = None
    if "--filter" in a:
        want = a[a.index("--filter") + 1]
    for n, labels in st["c"].items():
        if want is None:
            out += n + "\n"
        else:
            k, _, v = want[len("label="):].partition("=")
            if k in labels and (not v or labels[k] == v):
                out += n + "\n"
elif a[:1] == ["inspect"]:
    key = a[a.index("--format") + 1].split('"')[1]
    out = st["c"].get(a[-1], {}).get(key, "")
elif a[:1] == ["rm"]:
    if "-v" not in a:
        st["rm_without_v"] = True
    for n in a[1:]:
        # A pod's infra container does not go by itself (measured on
        # Podman 5.8.9: the remove is refused, the pod stays whole).
        if not n.startswith("-") and not st["c"].get(n, {}).get("infra"):
            st["c"].pop(n, None)
elif a[:2] == ["pod", "create"]:
    labels, name, i = {}, None, 2
    while i < len(a):
        if a[i] == "--label":
            k, _, v = a[i + 1].partition("=")
            labels[k] = v
            i += 2
        elif a[i] == "--name":
            name = a[i + 1]
            i += 2
        else:
            i += 1
    st.setdefault("p", {})[name] = labels
    # The infra container of the pod, with the pod's labels (as Podman
    # 5.8.9 makes it; measured 22.12.2026).
    st["c"][name + "-infra"] = dict(labels, infra=name)
    out = name
elif a[:3] == ["pod", "ps", "-q"]:
    want = a[a.index("--filter") + 1] if "--filter" in a else None
    for n, labels in st.get("p", {}).items():
        if want is None:
            out += n + "\n"
        else:
            k, _, v = want[len("label="):].partition("=")
            if k in labels and (not v or labels[k] == v):
                out += n + "\n"
elif a[:2] == ["pod", "inspect"]:
    key = a[a.index("--format") + 1].split('"')[1]
    out = st.get("p", {}).get(a[-1], {}).get(key, "")
elif a[:2] == ["pod", "rm"]:
    for n in a[2:]:
        if not n.startswith("-") and n in st.get("p", {}):
            del st["p"][n]
            st["c"].pop(n + "-infra", None)
json.dump(st, open(st_path, "w"))
print(out.strip())
sys.exit(rc)
'''

_fdir = _tf.mkdtemp()
_fcli = os.path.join(_fdir, "docker")
with open(_fcli, "w", encoding="utf-8") as _f:
    _f.write(_FAKE)
os.chmod(_fcli, 0o755)
_fstate = os.path.join(_fdir, "state.json")


def _fset(containers, calls=None):
    with open(_fstate, "w", encoding="utf-8") as f:
        _json.dump({"c": containers, "calls": calls or []}, f)


def _fget():
    with open(_fstate, encoding="utf-8") as f:
        return _json.load(f)


os.environ["FAKE_STATE"] = _fstate
_LABEL = getattr(_lf, "LABEL", "ds.live.pid")

# A pid that certainly does not live: a child that has been reaped.
_dead = _sp.Popen([sys.executable, "-c", "pass"])
_dead.wait()
_dead_pid = str(_dead.pid)

_sweep_ok = _keeps = _calls_ok = _own_label = False
try:
    _fset({"gone": {_LABEL: _dead_pid},
           "alive": {_LABEL: str(os.getpid())},
           "plain": {},
           "other": {"some.label": _dead_pid},
           "odd": {_LABEL: "not-a-pid"}})
    _lf.sweep(_fcli)
    _st = _fget()
    _sweep_ok = "gone" not in _st["c"]
    _keeps = all(n in _st["c"]
                 for n in ("alive", "plain", "other", "odd"))
    _verbs = {c[0] for c in _st["calls"]}
    _calls_ok = (_verbs <= {"ps", "inspect", "rm"}
                 and not _st.get("rm_without_v")
                 and any(c[:3] == ["rm", "-f", "-v"] for c in _st["calls"]))
except Exception as _e:                                    # noqa: BLE001
    print(f"      → sweep: {type(_e).__name__}: {_e}")
checks["the sweep removes a container labelled with a pid that is gone"] = (
    _sweep_ok)
checks["…and leaves a living pid, an unlabelled one and a foreign label"] = (
    _keeps)
checks["…with `rm -f -v` and no other verb than ps, inspect and rm"] = (
    _calls_ok)

try:
    _fset({})
    _lf.start(["run", "-d", "--name", "mine", "alpine"], cli=_fcli)
    _own_label = (_fget()["c"].get("mine", {}).get(_LABEL)
                  == str(os.getpid()))
except Exception as _e:                                    # noqa: BLE001
    print(f"      → start: {type(_e).__name__}: {_e}")
checks["a container the fixture starts carries the pid of its run"] = (
    _own_label)

_CHILD = (
    "import os, sys, time\n"
    "sys.path.insert(0, %r)\n"
    "import livefixture as lf\n"
    "lf.start(['run', '-d', '--name', 'child', 'alpine'], cli=%r)\n"
    "print('ready', flush=True)\n"
    "if sys.argv[1] == 'wait':\n"
    "    time.sleep(60)\n")


def _child(mode, state):
    _fset(state)
    p = _sp.Popen([sys.executable, "-c", _CHILD % (_HERE, _fcli), mode],
                  stdout=_sp.PIPE, text=True)
    try:
        line = p.stdout.readline()
        if line.strip() != "ready":
            p.kill()
            return None, None
        if mode == "wait":
            p.send_signal(_signal.SIGTERM)
        p.wait(timeout=30)
        return p.returncode, _fget()
    except Exception:                                      # noqa: BLE001
        p.kill()
        return None, None


_rc, _st = _child("exit", {"gone": {_LABEL: _dead_pid}, "plain": {},
                           "alive": {_LABEL: str(os.getpid())}})
checks["at its start a run removes what a dead run left, and only that"] = (
    _st is not None and "gone" not in _st["c"] and "plain" in _st["c"])
checks["a run that ends normally removes its own containers"] = (
    _st is not None and "child" not in _st["c"])
checks["…and not those of another run that still lives"] = (
    _st is not None and "alive" in _st["c"])
_rc, _st = _child("wait", {})
checks["a run that gets SIGTERM removes its own containers"] = (
    _st is not None and "child" not in _st["c"])
checks["…and still ends by that signal"] = _rc == -_signal.SIGTERM


# A pod is not a container: its infra container carries no label of its
# own making and cannot be removed by itself. The Podman procedure made
# its pod without a label, so a run killed with -9 left the pod and its
# infra container for good (measured on Podman 5.8.9 in a throwaway
# container, 22.12.2026: after the next run's sweep the member and its
# volume were gone, the pod and `<id>-infra` still there). The stand-in
# is called `podman` here: only Podman is asked about pods.
_fpod = os.path.join(_fdir, "podman")
with open(_fpod, "w", encoding="utf-8") as _f:
    _f.write(_FAKE)
os.chmod(_fpod, 0o755)


def _fset_pods(pods, containers=None):
    with open(_fstate, "w", encoding="utf-8") as f:
        _json.dump({"c": containers or {}, "p": pods, "calls": []}, f)


_stamp = getattr(_lf, "stamp")
_pod_label = _stamp(["pod", "create", "--name", "x"])
checks["a pod the fixture stamps carries the pid of its run"] = (
    _pod_label[:2] == ["pod", "create"]
    and f"{_LABEL}={os.getpid()}" in _pod_label
    and _pod_label[-2:] == ["--name", "x"])
_pod_gone = _pod_kept = _pod_verbs = _docker_unasked = False
try:
    _fset({})
    for _pn, _pv in (("deadpod", _dead_pid), ("livepod", str(os.getpid())),
                     ("oddpod", "not-a-pid")):
        _sp.run([_fpod, "pod", "create", "--label", f"{_LABEL}={_pv}",
                 "--name", _pn], capture_output=True)
    _sp.run([_fpod, "pod", "create", "--name", "plainpod"],
            capture_output=True)
    _sp.run([_fpod, "run", "--label", f"{_LABEL}={_dead_pid}", "--name",
             "member", "alpine"], capture_output=True)
    _st0 = _fget()
    _st0["calls"] = []
    with open(_fstate, "w", encoding="utf-8") as _f:
        _json.dump(_st0, _f)
    _lf.sweep(_fpod)
    _st = _fget()
    _pod_gone = ("deadpod" not in _st["p"] and "member" not in _st["c"]
                 and "deadpod-infra" not in _st["c"])
    _pod_kept = (all(n in _st["p"]
                     for n in ("livepod", "oddpod", "plainpod"))
                 and all(n + "-infra" in _st["c"]
                         for n in ("livepod", "oddpod", "plainpod")))
    _pod_verbs = (any(c[:3] == ["pod", "rm", "-f"] for c in _st["calls"])
                  and {c[0] for c in _st["calls"]} <= {"ps", "inspect", "rm",
                                                        "pod"}
                  and {c[1] for c in _st["calls"] if c[0] == "pod"}
                  <= {"ps", "inspect", "rm"})
    # The same state through a CLI that is not Podman: no `pod` verb.
    _st0["calls"] = []
    with open(_fstate, "w", encoding="utf-8") as _f:
        _json.dump(_st0, _f)
    _lf.sweep(_fcli)
    _docker_unasked = not any(c[:1] == ["pod"] for c in _fget()["calls"])
except Exception as _e:                                    # noqa: BLE001
    print(f"      → pod sweep: {type(_e).__name__}: {_e}")
checks["the sweep removes a pod labelled with a pid that is gone, its "
       "infra container and its member with it"] = _pod_gone
checks["…and leaves a living run's pod, an unlabelled one and one whose "
       "label holds no pid"] = _pod_kept
checks["…with `pod rm -f`, and no other pod verb than ps, inspect and "
       "rm"] = _pod_verbs
checks["…a CLI that is not Podman is never asked about pods"] = (
    _docker_unasked)

_CHILD_POD = (
    "import os, subprocess, sys, time\n"
    "sys.path.insert(0, %r)\n"
    "import livefixture as lf\n"
    "cli = %r\n"
    "lf.arm(cli)\n"
    "subprocess.run([cli] + lf.stamp(['pod', 'create', '--name', 'cpod']),"
    " capture_output=True)\n"
    "print('ready', flush=True)\n")
_fset_pods({"livepod": {_LABEL: str(os.getpid())}},
           {"livepod-infra": {_LABEL: str(os.getpid()), "infra": "livepod"}})
_pc = _sp.run([sys.executable, "-c", _CHILD_POD % (_HERE, _fpod)],
              capture_output=True, text=True)
_st = _fget()
checks["a run that ends removes its own pod"] = (
    "ready" in _pc.stdout and "cpod" not in _st.get("p", {})
    and any(c[:2] == ["pod", "create"] for c in _st["calls"]))
checks["…and not the pod of another run that still lives"] = (
    "livepod" in _st.get("p", {}))


def _unstamped_pods(src):
    """Line numbers of `pod create` argument lists that are not handed
    to `lf.stamp(...)`: such a pod carries no label, and nothing removes
    it after a kill."""
    tree = ast.parse(src)
    stamped = set()
    for n in ast.walk(tree):
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == "stamp"
                and isinstance(n.func.value, ast.Name)
                and n.func.value.id in ("lf", "livefixture")):
            stamped.update(id(a) for a in n.args)
    out = []
    for n in ast.walk(tree):
        if not isinstance(n, (ast.List, ast.Tuple)):
            continue
        texts = [e.value for e in n.elts
                 if isinstance(e, ast.Constant) and isinstance(e.value, str)]
        if any(a == "pod" and b == "create"
               for a, b in zip(texts, texts[1:])) and id(n) not in stamped:
            out.append(n.lineno)
    return out


def _live_sources():
    for f in sorted(os.listdir(_HERE)):
        if not f.endswith(".py") or f == "test_live_fixtures.py":
            continue
        s = open(os.path.join(_HERE, f), encoding="utf-8").read()
        if f in ("livefixture.py", "sim_crashloop.py") or \
                _re.search(r"^\s*import livefixture\b", s, _re.M):
            yield f, s


def _string_lists(src):
    for elts in _argv_sequences(ast.parse(src)):
        yield [e.value for e in elts
               if isinstance(e, ast.Constant) and isinstance(e.value, str)]


_rm_no_v, _always, _seen = [], [], []
for _f, _s in _live_sources():
    _seen.append(_f)
    for _l in _string_lists(_s):
        # `docker context rm -f` and `podman pod rm -f` are not
        # containers; a pod has no -v of its own.
        if "rm" in _l and "-f" in _l and "-v" not in _l and \
                "context" not in _l and "pod" not in _l:
            _rm_no_v.append(_f)
        if any(a == "--restart" and b == "always"
               for a, b in zip(_l, _l[1:])):
            _always.append(_f)
    # `args.append("--restart=always")` is no list literal.
    if any(isinstance(_n, ast.Constant) and _n.value == "--restart=always"
           for _n in ast.walk(ast.parse(_s))):
        _always.append(_f)
checks["the scan saw the live procedures"] = (
    "livefixture.py" in _seen and "sim_crashloop.py" in _seen
    and "test_trust_running.py" in _seen and len(_seen) >= 12)
checks["no live procedure removes a container with `rm -f` and no `-v`"] = (
    not _rm_no_v)
if _rm_no_v:
    print(f"      → {sorted(set(_rm_no_v))}")
checks["no live procedure starts a container with restart always"] = (
    not _always)
if _always:
    print(f"      → {sorted(set(_always))}")
# livefixture.py itself only compares against the two words.
_bare_pods = {f: _unstamped_pods(s) for f, s in _live_sources()
              if f != "livefixture.py" and _unstamped_pods(s)}
checks["no live procedure makes a pod without the fixture's label"] = (
    not _bare_pods)
if _bare_pods:
    print(f"      → {_bare_pods}")
checks["…and the scan finds one that does, and passes one that goes "
       "through lf.stamp"] = (
    bool(_unstamped_pods(
        'pb.run(["pod", "create", "--name", POD], timeout=60)\n'))
    and not _unstamped_pods(
        'pb.run(lf.stamp(["pod", "create", "--name", POD]), timeout=60)\n'))

if _sh.which("docker") and _lf.daemon_available():
    _have = _sp.run(["docker", "image", "inspect", "alpine"],
                    capture_output=True).returncode == 0
    if _have:
        _n = _lf.name("ds-vol-probe")
        _lf.start(["run", "-d", "--name", _n, "-v", "/ds-anon",
                   "alpine", "sleep", "60"])
        # The one volume this container made, by name: a count of all
        # volumes would race with whatever else runs on the machine.
        _vol = _sp.run(["docker", "inspect", "--format",
                        "{{range .Mounts}}{{.Name}}{{end}}", _n],
                       capture_output=True, text=True).stdout.strip()
        _lf.rm(_n)
        _left = bool(_vol) and _sp.run(
            ["docker", "volume", "inspect", _vol],
            capture_output=True).returncode == 0
        if _left:
            # A procedure that fails here must not leave the very thing it
            # measures behind (the mutation run of this check does).
            _sp.run(["docker", "volume", "rm", _vol], capture_output=True)
        checks["a real container with an anonymous volume leaves no volume"] = (
            bool(_vol) and not _left)

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
