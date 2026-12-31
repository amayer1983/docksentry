#!/usr/bin/env python3
"""A byte that is not UTF-8 in the CLI's output ends no reader.

A container's log, a label or an error message need not be UTF-8. The
reads used `text=True` without `errors=` (log reads through
`backend.logs()` excepted, they replaced already), so one such byte
raised `UnicodeDecodeError` out of the whole call, and in the event
watcher it ended the thread that reads the stream.

What is checked, against a stand-in CLI (a script that writes a 0xff
byte into everything it prints), through the real `DockerBackend` and the
real `EventWatcher`:

  * every read and write method of the backend returns, the byte shown as
    U+FFFD; bytes stay bytes with `text=False`; valid UTF-8 is unchanged;
  * the watcher gets past the bad line, is still alive and records the
    next event;
  * what is written back into a recreate is not altered: the update, the
    dependent's recreate and the self-update fail on the byte, as they
    did before, with nothing stopped, and the compose labels are not
    handed on;
  * each `text=True` call of `app/` says `errors="replace"`, apart from
    the three in the self-update's swap, which stay as they are.

Whether a real daemon ever passes such a byte on was not asked.
`--app DIR` runs it against another tree. Exits non-zero on any failure.
"""

import ast
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
APP = (os.path.abspath(sys.argv[sys.argv.index("--app") + 1])
       if "--app" in sys.argv else os.path.join(ROOT, "app"))
sys.path.insert(0, APP)

import container_backend                                    # noqa: E402
import selfupdate                                           # noqa: E402
import update_checker                                       # noqa: E402
from container_backend import DockerBackend                 # noqa: E402
from event_watcher import EventWatcher                      # noqa: E402
from telegram_bot import TelegramBot                        # noqa: E402
from update_checker import UpdateChecker                    # noqa: E402

checks = {}


def check(label, ok, why=""):
    checks[label] = bool(ok)
    if not ok and why:
        print(f"      → {label}: {why}")


def attempt(fn):
    """What `fn` answers, or the exception it raised."""
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            return fn()
    except BaseException as e:                      # noqa: BLE001
        return e


TMP = tempfile.mkdtemp(prefix="d19b-cli-")
CALLS = os.path.join(TMP, "calls")

#: The stand-in CLI. `MODE` in its environment picks the answer.
STAND_IN = r'''#!PYTHON
import json, os, sys, time
args = sys.argv[1:]
with open(CALLS, "a") as f:
    f.write(json.dumps(args) + "\n")
out = sys.stdout.buffer
if args[0] == "events":
    def event(name):
        return (b'{"Action":"die","Actor":{"Attributes":{"name":"' + name +
                b'","exitCode":"1"}}}\n')
    out.write(event(b"bad\xff")); out.write(event(b"after")); out.flush()
    time.sleep(30)
elif os.environ.get("MODE") == "healthy":
    out.write("web|gr\u00fcn\n".encode("utf-8"))
elif "inspect" in args:
    out.write(b'[{"Id":"abc123","Name":"/web","Config":{"Image":"nginx:1",'
              b'"Env":["A=x\xff"],"Labels":{}},"HostConfig":{},'
              b'"State":{"Running":true}}]\n')
else:
    out.write(b"web\xff|nginx\n")
    sys.stderr.buffer.write(b"said\xff\n")
'''

CLI = os.path.join(TMP, "docker")
with open(CLI, "w", encoding="utf-8") as f:
    f.write(STAND_IN.replace("PYTHON", sys.executable)
            .replace("open(CALLS", "open(%r" % CALLS))
os.chmod(CLI, 0o755)


def backend():
    b = DockerBackend()
    b.cli_binary = CLI
    return b


def calls():
    try:
        with open(CALLS, encoding="utf-8") as f:
            return [json.loads(l) for l in f]
    except OSError:
        return []


def forget():
    with contextlib.suppress(OSError):
        os.remove(CALLS)


# ── every method of the backend returns ────────────────────────────────
b = backend()
READS = [
    ("ps", lambda: b.ps()),
    ("inspect", lambda: b.inspect("web")),
    ("image_inspect", lambda: b.image_inspect("nginx")),
    ("info", lambda: b.info()),
    ("version", lambda: b.version()),
    ("stats", lambda: b.stats()),
    ("system_df", lambda: b.system_df()),
    ("logs", lambda: b.logs("web")),
    ("pull", lambda: b.pull("nginx")),
    ("stop", lambda: b.stop("web")),
    ("kill", lambda: b.kill("web")),
    ("restart", lambda: b.restart("web")),
    ("image_prune", lambda: b.image_prune()),
    ("image_save", lambda: b.image_save("nginx", "x")),
    ("run", lambda: b.run(["ps"])),
    ("run with merge_stderr", lambda: b.run(["ps"], merge_stderr=True)),
]
for name, fn in READS:
    r = attempt(fn)
    check(f"{name} returns, the bad byte replaced",
          not isinstance(r, BaseException) and "\ufffd" in r.stdout,
          repr(r)[:160])
r = attempt(lambda: b.run(["ps"]))
check("…stderr too", not isinstance(r, BaseException)
      and r.stderr == "said\ufffd\n", repr(r)[:160])
r = attempt(lambda: b.run(["ps"], text=False))
check("text=False stays bytes, the byte in them",
      not isinstance(r, BaseException) and r.stdout == b"web\xff|nginx\n",
      repr(r)[:160])
os.environ["MODE"] = "healthy"
r = attempt(lambda: b.ps())
check("a healthy answer is what it was",
      not isinstance(r, BaseException) and r.stdout == "web|gr\u00fcn\n",
      repr(r)[:160])
del os.environ["MODE"]


# ── the event watcher ──────────────────────────────────────────────────
w = EventWatcher(backend(), lambda: "SNAP", log=lambda *a: None)
with contextlib.redirect_stdout(io.StringIO()):
    hook, died = __import__("threading").excepthook, []
    __import__("threading").excepthook = lambda a: died.append(a.exc_type)
    w.start()
    deadline = time.monotonic() + 10
    seen = False
    while time.monotonic() < deadline and not died:
        if "after" in w._evidence:
            seen = True
            break
        time.sleep(0.05)
    alive = w._thread.is_alive()
    w.stop()
    w._thread.join(timeout=10)
    __import__("threading").excepthook = hook
check("the watcher records the event after the bad line", seen,
      f"evidence: {list(w._evidence)}, thread died of: {died}")
check("…and its thread is still alive", alive and not died, str(died))


# ── what is written back is not altered ────────────────────────────────
def checker():
    cfg = types.SimpleNamespace(
        docker_stop_timeout=10, container_cli="docker", debug=False,
        language="en", inflight_file=os.path.join(TMP, "inflight.json"),
        pull_timeout=60, data_dir=TMP)
    c = UpdateChecker(cfg, backend=backend())
    c._save_history = lambda *a, **k: None
    c._get_image_created = lambda *a: "?"
    c._before_ref = lambda n, i: i
    return c


MOVES = ("stop", "rename", "rm", "run", "kill", "create")


def moved():
    return [a for a in calls() if a[0] in MOVES]


for label, fn in (
        ("the update's rebuild",
         lambda: checker()._update_standalone("web", "nginx:1")),
        ("a dependent's recreate",
         lambda: checker().recreate_dependent("web", "vpn")),
        ("the compose labels",
         lambda: checker()._get_compose_info("web"))):
    forget()
    r = attempt(fn)
    # The update answers for its own exceptions, the other two raise.
    check(f"{label}: fails on the byte, as before",
          isinstance(r, UnicodeDecodeError)
          or (isinstance(r, tuple) and r[0] is False
              and "can't decode byte 0xff" in str(r[1])), repr(r)[:200])
    check(f"…{label}: nothing was stopped", not moved(), str(moved()))

# The image's own config, compared with the container's: unreadable, as
# before, never a changed one.
forget()
check("the image's defaults: unreadable rather than altered",
      attempt(lambda: checker()._get_image_defaults("nginx")) is None)
_default = container_backend.default_backend
container_backend.default_backend = backend
check("the image's config: unreadable rather than altered",
      attempt(lambda: UpdateChecker._image_config("sha256:abc")) is None)
_resolve = UpdateChecker.__dict__["_resolve_own_full"]
UpdateChecker._resolve_own_full = staticmethod(
    lambda *a, **k: ("abc123", False, True))
forget()
sent = []
ctx = types.SimpleNamespace(
    send_message=lambda m, **k: sent.append(m), t=lambda k, **kw: k,
    config=types.SimpleNamespace(data_dir=TMP))
r = attempt(lambda: selfupdate.run(ctx))
check("the self-update: fails on the byte in our own inspect",
      isinstance(r, UnicodeDecodeError), repr(r)[:200])
check("…the self-update: nothing was pulled or started",
      [a[0] for a in calls()] == ["inspect"], str(calls()))
forget()
r = attempt(lambda: TelegramBot._check_selfupdate_auto_locked(
    types.SimpleNamespace(config=ctx.config)))
check("the automatic self-update check: fails on the byte too",
      isinstance(r, UnicodeDecodeError), repr(r)[:200])
check("…nothing was pulled or started there either",
      [a[0] for a in calls()] == ["inspect"], str(calls()))
# The other direction: who only looks at our own inspect gets it.
r = attempt(UpdateChecker.inspect_self)
check("our own inspect, read to be looked at, returns",
      isinstance(r, dict) and r["Config"]["Env"] == ["A=x\ufffd"],
      repr(r)[:200])
UpdateChecker._resolve_own_full = _resolve
container_backend.default_backend = _default


# ── every text=True call of app/ ───────────────────────────────────────
# The pull and the inspect of the self-update can only be reached through
# the self-update itself; read from the source, call by call.
SWAP = {("selfupdate.py", "_prepare_helper"), ("selfupdate.py", "swap")}
strict, seen_calls, left = [], 0, 0
for name in sorted(os.listdir(APP)):
    if not name.endswith(".py"):
        continue
    with open(os.path.join(APP, name), encoding="utf-8") as f:
        tree = ast.parse(f.read())
    funcs = [n for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        kws = {k.arg: k.value for k in node.keywords}
        value = kws.get("text")
        if not (isinstance(value, ast.Constant) and value.value is True):
            continue
        # A backend call passing text=True on gets the backend's decoding.
        if ast.unparse(node.func).split(".")[0] != "subprocess":
            continue
        seen_calls += 1
        inside = {fn.name for fn in funcs
                  if fn.lineno <= node.lineno <= fn.end_lineno}
        if any((name, fn) in SWAP for fn in inside):
            left += 1
            continue
        errors = kws.get("errors")
        if not (isinstance(errors, ast.Constant)
                and errors.value == "replace"):
            strict.append(f"{name}:{node.lineno}")
check("every raw text=True call replaces a bad byte", not strict,
      ", ".join(strict))
check("…three of the self-update's swap are left as they were", left == 3,
      f"{left} of {seen_calls}")


shutil.rmtree(TMP, ignore_errors=True)
passed = sum(checks.values())
for label, ok in checks.items():
    print(f"  {'PASS' if ok else 'FAIL'}  {label}")
print(f"\n{passed}/{len(checks)} passed")
sys.exit(0 if passed == len(checks) else 1)
