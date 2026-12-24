#!/usr/bin/env python3
"""Every call that runs while a host's update lock is held has a bound.

A step that can wait for ever under the lock holds that host's updates
for ever. The decision of 04.12. is: no watchdog, the calls carry time
limits, and that is shown by a test, not by a comment. This is the
test.

The stand-in is the `docker` CLI itself, put where `subprocess.run`
sits, so the real backend, the real checker and the real self-update
code run on top of it. Two ways to use it:

  answers  every call gets a plausible answer, and the call is written
           down with the time limit it was given. A call with no limit
           is written down as "would wait for ever".
  never    nothing ever answers: a call with a limit raises
           TimeoutExpired after that limit, a call without one is
           written down the same way and cut off.

Driven through it: one standalone update (claim, update, release), the
same with a start that fails (the rollback), a compose update, a
dependent's recreate, a cleanup with the local-image backup on, and the
self-update up to the helper's start (the helper's own `docker run` is
refused, so the swap stops where the process would be stopped). Each
must end with no call without a limit and with the lock free; in
`never` mode, too, and then the claim must also be given back.

The table below is the list of what runs under the lock and with which
bound. A bound that changes, a call that is new and one that is gone
all turn the test red, so the list cannot rot. Where a bound comes from
a setting or from the container's own configuration, the table says
which; the value here is the one the default settings give.

Not driven, but scanned: no `subprocess.run/call/check_output/
check_call` anywhere in app/ without a `timeout=`, no `os.system`, no
`from subprocess import …`, and every `urlopen` / `create_connection`
with a timeout. The one `Popen` (the `events` stream of
event_watcher.py) is named: it is not under a lock.
"""
import ast
import contextlib
import glob
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, "..", "app")
sys.path.insert(0, APP)

import selfupdate  # noqa: E402
import version as _version  # noqa: E402
import container_backend as cb  # noqa: E402
from config import Config  # noqa: E402
from container_store import ContainerStore  # noqa: E402
from update_checker import UpdateChecker as _UC  # noqa: E402
from update_engine import UpdateEngine  # noqa: E402

checks = {}

OWN = "ds"
HELPER = f"{OWN}_updater"
NEW_ID = "sha256:" + "ab" * 32
OLD_ID = "sha256:" + "01" * 32
IMAGE_CFG = {"Entrypoint": ["python3", "/app/main.py"], "Cmd": None,
             "Labels": {"org.opencontainers.image.version": "3.0.1"},
             "Healthcheck": None}


def _inspect_json(name):
    return [{"Id": "a" * 64, "Name": "/" + name, "Image": "sha256:" + "b" * 64,
             "State": {"Running": True, "Status": "running"},
             "Config": {"Image": "nginx:1", "Labels": {}, "Env": [],
                        "Cmd": None, "Entrypoint": None},
             "HostConfig": {"NetworkMode": "default",
                            "RestartPolicy": {"Name": "no"},
                            "PortBindings": {}},
             "NetworkSettings": {"Networks": {"bridge": {}}},
             "Mounts": []}]


class Cli:
    """The `docker` binary, as `subprocess.run` sees it."""

    def __init__(self, mode, fail_run=False):
        self.mode = mode
        self.fail_run = fail_run
        #: (what the call was, the limit it was given)
        self.calls = []
        #: calls that were given no limit: they would wait for ever
        self.forever = []

    @staticmethod
    def key(argv):
        a = list(argv)
        if a[:1] in (["docker"], ["podman"]):
            a = a[1:]
        if a[:1] == ["compose"]:
            # compose -f <file> -p <project> <verb> …
            verb = [x for x in a if x in ("pull", "up")]
            return "compose " + (verb[0] if verb else "?")
        if a[:2] == ["image", "inspect"]:
            return "image inspect" + (" --format" if "--format" in a else "")
        if a[:1] == ["image"]:
            return " ".join(a[:2])
        if a[:1] == ["inspect"]:
            return "inspect" + (" --format" if "--format" in a else "")
        if a[:1] == ["rm"]:
            return "rm -f"
        if a[:1] == ["ps"]:
            return " ".join(a[:2]) if a[1:2] == ["-a"] else "ps"
        return a[0] if a else ""

    @staticmethod
    def caller():
        """The function in app/ that asked: the first frame outside
        the backend, so each call site has its own row."""
        f = sys._getframe(2)
        while f is not None:
            fn = os.path.basename(f.f_code.co_filename)
            if fn not in ("container_backend.py", "test_lock_bounds.py"):
                return f"{fn[:-3]}.{f.f_code.co_name}"
            f = f.f_back
        return "?"

    def __call__(self, argv, **kw):
        t = kw.get("timeout")
        self.calls.append((self.caller() + ": " + self.key(argv), t))
        if t is None:
            self.forever.append(list(argv))
            raise subprocess.TimeoutExpired(argv, 0)
        if self.mode == "never" or (self.mode == "stop_hangs"
                                    and self.key(argv) == "stop"):
            raise subprocess.TimeoutExpired(argv, t)
        return self.answer(list(argv))

    def answer(self, argv):
        a = argv[1:] if argv[:1] in (["docker"], ["podman"]) else argv
        R = types.SimpleNamespace
        out, rc, err = "", 0, ""
        if a[:1] == ["inspect"] and a[-1] == HELPER:
            return R(returncode=1, stdout="", stderr="Error: No such object")
        if a[:2] == ["pull", "docker:cli"]:
            pass
        elif a[:1] == ["inspect"] and "--format" not in a:
            out = json.dumps(_inspect_json(a[-1]))
        elif a[:1] == ["inspect"] and any("{{.Id}}||{{.Created}}" in x
                                          for x in a):
            out = f"{NEW_ID}||2026-12-02T00:00:00Z"
        elif a[:1] == ["inspect"]:
            out = "running"
        elif a[:2] == ["image", "inspect"] and "--format" not in a:
            out = json.dumps([{"Id": NEW_ID, "RepoTags": ["loc:1"],
                               "RepoDigests": [], "Config": IMAGE_CFG}])
        elif a[:2] == ["image", "inspect"] and any(
                x == "{{json .Config}}" for x in a):
            out = json.dumps(IMAGE_CFG)
        elif a[:2] == ["image", "ls"]:
            out = "sha256:" + "cd" * 32 + "\n"
        elif a[:1] == ["run"] and self.fail_run and "docker:cli" not in a:
            rc, err = 1, "Error: refused"
        elif a[:1] == ["run"] and "docker:cli" in a:
            rc, err = 1, "refused here"
        elif a[:1] == ["rm"] and a[-1:] == [HELPER]:
            pass
        return R(returncode=rc, stdout=out, stderr=err)


class Clock:
    """The waits of the health check run on a clock that only the
    sleeps move: the environment, not the decision."""

    def __init__(self):
        self.off = 0.0
        self.real = (time.sleep, time.monotonic, time.time)

    def sleep(self, s):
        self.off += max(0.0, float(s))

    def monotonic(self):
        return self.real[1]() + self.off

    def time(self):
        return self.real[2]() + self.off


@contextlib.contextmanager
def daemon(cli):
    saved = (subprocess.run, _UC.__dict__["inspect_self"], _version.VERSION)
    clk = Clock()
    time.sleep, time.monotonic, time.time = clk.sleep, clk.monotonic, clk.time
    subprocess.run = cli
    _UC.inspect_self = staticmethod(lambda *a, **k: {
        "Name": f"/{OWN}", "Image": OLD_ID, "Created": "2026-11-29T00:00:00Z",
        "Config": {"Image": "repo/ds:latest", "Env": [], "Labels": {},
                   "Healthcheck": None,
                   "Entrypoint": ["python3", "/app/main.py"], "Cmd": None},
        "HostConfig": {}, "Mounts": []})
    _version.VERSION = "3.0.0"
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            yield
    finally:
        subprocess.run, _UC.inspect_self, _version.VERSION = saved
        time.sleep, time.monotonic, time.time = clk.real


TMP = tempfile.mkdtemp(prefix="ds-lockbounds-")
os.environ["DATA_DIR"] = TMP
CFG = Config.from_env()
os.environ.pop("DATA_DIR", None)
CFG.language = "en"
CFG.cleanup_backup_local_only = True
CFG.cleanup_backup_dir = os.path.join(TMP, "backups")
CFG.selfupdate_helper_log = os.path.join(TMP, "selfupdate_helper.log")
CFG.selfupdate_marker_file = os.path.join(TMP, "selfupdate_marker.json")
CFG.selfupdate_rollback_file = os.path.join(TMP, "rolled_back.json")
CFG.history_file = os.path.join(TMP, "history.json")
CFG.restart_request_file = os.path.join(TMP, "restart_request.json")
PROJ = os.path.join(TMP, "proj")
os.makedirs(PROJ, exist_ok=True)
COMPOSE = os.path.join(PROJ, "docker-compose.yml")
with open(COMPOSE, "w", encoding="utf-8") as f:
    f.write("services:\n  web:\n    image: nginx:1\n")


def make():
    store = ContainerStore(CFG)
    eng = UpdateEngine(CFG, store, sleep=lambda s: None)
    chk = _UC(CFG, backend=cb.DockerBackend())
    chk._save_history = lambda *a, **k: None
    return eng, chk


def s_update(eng, chk):
    with eng.update_claim() as got:
        assert got
        chk.update_container("web", "nginx:1")


def s_compose(eng, chk):
    with eng.update_claim() as got:
        assert got
        chk.update_container("web", "nginx:1", compose_project="proj",
                             compose_service="web", compose_file=COMPOSE,
                             compose_dir=PROJ)


def s_dependent(eng, chk):
    with eng.update_claim() as got:
        assert got
        chk.recreate_dependent("dep", "web")


def s_cleanup(eng, chk):
    eng.cleanup_guarded(chk)


def s_selfupdate(eng, chk):
    lock = threading.Lock()
    said = []
    ctx = types.SimpleNamespace(
        engine=eng, config=CFG, t=lambda k, **kw: f"<{k}>",
        send_message=lambda text, **kw: said.append(text),
        tell=lambda text, skip=(): said.append(text),
        _update_lock=lock, _queued_selfupdate=None, _swap_in_flight=False)
    try:
        selfupdate.start(ctx)
    finally:
        # The swap keeps the lock on purpose once the helper is started;
        # here the helper's start is refused, so it must be free.
        s_selfupdate.lock = lock


SCENARIOS = [
    ("update", s_update, False), ("rollback", s_update, True),
    ("compose", s_compose, False), ("dependent", s_dependent, False),
    ("cleanup", s_cleanup, False), ("selfupdate", s_selfupdate, False),
]


def drive(name, fn, fail_run, mode):
    eng, chk = make()
    cli = Cli(mode, fail_run=fail_run)
    crashed = ""
    with daemon(cli):
        try:
            fn(eng, chk)
        except Exception as e:                       # noqa: BLE001
            crashed = f"{type(e).__name__}: {e}"
    lock_free = (not eng.update_running) and (
        name != "selfupdate" or not s_selfupdate.lock.locked())
    return cli, lock_free, crashed


# ── the list ─────────────────────────────────────────────────────────
# call site: verb -> (the limits it ran with in the drive, where the
# bound comes from). With the default settings: DOCKER_STOP_TIMEOUT 60,
# PULL_TIMEOUT 1800.
#   const       a number in the call
#   default     no limit in the call: ContainerBackend.default_timeout,
#               60 s local, 30 s remote
#   lifecycle   UpdateChecker._lifecycle_timeout() = max(30, DOCKER_STOP_TIMEOUT)
#   setting     a setting (the formula is named)
#   container   the container's own configuration (the formula is named)
UC = "update_checker."
SU = "selfupdate."
EXPECT = {
    # the self-update, up to the helper's start
    SU + "run: pull": ({1800}, "setting: PULL_TIMEOUT (pull_timeout_of)"),
    SU + "run: inspect --format": ({30}, "const: selfupdate.INSPECT_TIMEOUT"),
    SU + "helper_running: inspect --format": ({10}, "const"),
    SU + "_prepare_helper: image inspect": ({10}, "const"),
    SU + "_prepare_helper: rm -f": ({10}, "const"),
    SU + "swap: pull": ({120}, "const (docker:cli)"),
    SU + "swap: run": ({30}, "const (the helper's launch)"),
    # the update
    UC + "_update_standalone: image inspect --format":
        ({60}, "default"),
    UC + "_update_standalone: pull":
        ({1800}, "setting: PULL_TIMEOUT"),
    UC + "_update_standalone: inspect": ({60}, "default"),
    UC + "_update_standalone: rename": ({60}, "lifecycle"),
    UC + "_update_standalone: rm -f":
        ({30, 60}, "30 const (the old backup after the start), lifecycle"),
    UC + "_update_standalone: run": ({120}, "const"),
    UC + "_update_compose: compose pull": ({1800}, "setting: PULL_TIMEOUT"),
    UC + "_update_compose: compose up":
        ({180}, "setting: stop grace + 120 (DOCKER_STOP_TIMEOUT)"),
    UC + "_stop_container: stop":
        ({90}, "container: max(its StopTimeout, DOCKER_STOP_TIMEOUT) + 30"),
    UC + "_stop_container: kill": ({60}, "lifecycle"),
    UC + "_stop_container: inspect --format": ({5}, "const"),
    UC + "_container_exit_code: inspect --format": ({5}, "const"),
    UC + "_container_exists: inspect --format": ({10}, "const"),
    UC + "_probe_id: inspect --format": ({60}, "lifecycle"),
    UC + "_rename_container: rename": ({60}, "lifecycle"),
    UC + "_layer_farewell: inspect --format": ({15}, "const"),
    UC + "_get_image_created: image inspect --format": ({60}, "default"),
    UC + "_get_image_size: image inspect --format": ({60}, "default"),
    UC + "_get_image_version_label: image inspect --format": ({5}, "const"),
    UC + "image_version_label: image inspect --format": ({10}, "const"),
    UC + "_image_id: image inspect --format": ({60}, "default"),
    UC + "_image_config: image inspect --format": ({10}, "const"),
    UC + "_get_image_defaults: image inspect": ({10}, "const"),
    UC + "_container_image_id: inspect --format": ({60}, "default"),
    UC + "_cgroup_version: info": ({10}, "const"),
    UC + "get_container_labels: inspect --format": ({10}, "const"),
    UC + "running: ps": ({10}, "const"),
    UC + "_tail_logs: logs": ({10}, "const"),
    # the wait for the new container to be healthy: each call is bounded,
    # the loop by max(600 s, the container's start_period x 1.5)
    UC + "_wait_healthy: inspect --format": ({60}, "default; the loop: "
                                             "container, see above"),
    UC + "_restart_count: inspect --format": ({60}, "default"),
    UC + "_get_start_period_seconds: inspect --format": ({5}, "const"),
    # the rollback
    UC + "_rollback_to_old: rm -f": ({60}, "lifecycle"),
    UC + "_start_and_look: start": ({60}, "lifecycle"),
    # a dependent's recreate
    UC + "recreate_dependent: inspect": ({60}, "default"),
    UC + "recreate_dependent: rm -f": ({60}, "lifecycle"),
    UC + "recreate_dependent: run": ({120}, "const"),
    # the cleanup
    UC + "cleanup_images: image prune": ({180}, "const"),
    UC + "_backup_local_unused_images: ps -a": ({30}, "const"),
    UC + "_backup_local_unused_images: image ls": ({30}, "const"),
    UC + "_backup_local_unused_images: image inspect": ({30}, "const"),
    UC + "_backup_local_unused_images: image save": ({600}, "const"),
}


def observed(mode):
    seen = {}
    forever = []
    for name, fn, fr in SCENARIOS:
        cli, lock_free, crashed = drive(name, fn, fr, mode)
        for k, t in cli.calls:
            seen.setdefault(k, set()).add(t)
        forever += cli.forever
        checks[f"{mode}: {name}: no call without a bound"] = not cli.forever
        checks[f"{mode}: {name}: the lock is free afterwards"] = lock_free
        if mode != "never":
            # A hung call may end the update with an exception: the
            # batch turns that into a failed result. What matters
            # is the lock, above.
            checks[f"{mode}: {name}: nothing crashed ({crashed})"] = (
                not crashed)
        checks[f"{mode}: {name}: something ran"] = bool(cli.calls)
    return seen, forever


seen, forever = observed("answers")
seen_never, forever_never = observed("never")
# The stop that never answers falls through to the kill, and on.
seen_stop, _ = observed("stop_hangs")
checks["a stop that never answers is followed by a bounded kill"] = (
    {t for k, v in seen_stop.items() if k.endswith(": kill")
     for t in v} == {60})
every = {}
for part in (seen, seen_never, seen_stop):
    for k, v in part.items():
        every.setdefault(k, set()).update(v)
for k, v in sorted(every.items()):
    checks[f"bound of `{k}` is on the list ({sorted(map(str, v))})"] = (
        k in EXPECT and v == EXPECT[k][0])
for k, v in sorted(EXPECT.items()):
    checks[f"`{k}` on the list is still driven"] = k in every
# One claim waits instead of answering no: the scheduled pass's second
# try, behind a cleanup's prune (`claim_update_behind_prune`). Its limit
# is the limit that prune is given, so the pass never waits longer than
# one prune may take.
import update_engine as _ue  # noqa: E402
checks["the scheduled pass waits for a prune no longer than one prune "
       "is given"] = (
    every.get(UC + "cleanup_images: image prune")
    == {getattr(_ue, "PRUNE_WAIT_MAX", None)})

# ── the scan ─────────────────────────────────────────────────────────
POPEN_OK = {("event_watcher.py", "subprocess.Popen")}
scan_bad = []
for path in sorted(glob.glob(os.path.join(APP, "**", "*.py"), recursive=True)):
    rel = os.path.relpath(path, APP)
    if rel.startswith("lang" + os.sep):
        continue
    tree = ast.parse(open(path, encoding="utf-8").read())
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module == "subprocess":
            scan_bad.append((rel, n.lineno, "from subprocess import"))
        if isinstance(n, ast.Import):
            for al in n.names:
                if al.name == "subprocess" and al.asname:
                    scan_bad.append((rel, n.lineno, "import subprocess as"))
        if not isinstance(n, ast.Call):
            continue
        name = ast.unparse(n.func)
        kws = {k.arg: k.value for k in n.keywords}
        if name in ("subprocess.run", "subprocess.call",
                    "subprocess.check_output", "subprocess.check_call"):
            t = kws.get("timeout")
            if t is None or (isinstance(t, ast.Constant) and t.value is None):
                scan_bad.append((rel, n.lineno, name))
        elif name == "subprocess.Popen":
            if (os.path.basename(rel), name) not in POPEN_OK:
                scan_bad.append((rel, n.lineno, name))
        elif name in ("os.system", "os.popen"):
            scan_bad.append((rel, n.lineno, name))
        elif name.endswith("urlopen") and rel != "heartbeat.py":
            # heartbeat.py hands its opener a timeout at the call site;
            # it is not under a lock (its own test pins it).
            if "timeout" not in kws:
                scan_bad.append((rel, n.lineno, name))
        elif name.endswith("create_connection") and "timeout" not in kws \
                and len(n.args) < 2:
            scan_bad.append((rel, n.lineno, name))
checks["the scan finds no call of app/ without a bound"] = not scan_bad
if scan_bad:
    print("  scan:", scan_bad)

# The scan sees what is spelled the usual way; the drive sees what runs.
# The backend is the one place where a call with no limit turns into one:
r = Cli("answers")
with daemon(r):
    for be in (cb.DockerBackend(), cb.RemoteBackend("tcp://h:2375")):
        try:
            be.run(["ps"])
        except subprocess.TimeoutExpired:
            pass            # the stand-in cuts off a call that has no limit
checks["a backend call given no limit still gets one (local 60, remote 30)"] = (
    not r.forever and [t for _, t in r.calls] == [60, 30])

for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}")
failed = [k for k, v in checks.items() if not v]
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
