#!/usr/bin/env python3
"""What leaves a container alone, and the preview of what an update does,
say the same thing everywhere they are asked.

Three findings of the 3.0 audit, each measured before it was changed:

* A19 — `docker inspect` of several names exits 1 (Podman 125) as soon as
  ONE of them is gone, and still prints the JSON for all the others.
  Measured here, docker 29.5.3: `docker inspect docksentry no-such` →
  rc=1, a JSON array with the one entry, "error: no such object" on
  stderr; podman 4.9.3 the same with rc=125. `_labels_for` threw the whole
  answer away on any non-zero exit, so a `--rm` job finishing between
  `ps` and `inspect` switched off every `docksentry.pin`,
  `docksentry.enable=false` and `docksentry.exclude` label on the host
  for that sweep. Driven here through the real `get_running_containers`
  with a backend that answers exactly that.
* A10 — the monitor compared `EXCLUDE_CONTAINERS` by exact name while the
  update path takes wildcards (`name_matches`, #55). `systemd-*` kept
  `systemd-foo` out of updates and still alerted on it. Driven through
  the real `ContainerMonitor.tick`.
* A11 — the dry run decided Compose-or-standalone with one
  `os.path.isfile` on the raw label, the update with `_update_compose`'s
  own rules. Three cases disagreed: a remote host whose path happens to
  exist locally, a multi-file label, a relative label. Driven here as a
  matrix: the real `readouts.dry_run` against the real
  `UpdateChecker.update_container`, which is stopped at its first
  Compose command (a refused `compose pull`) or at the standalone
  recreate (recorded), so each row compares the path the preview names
  with the path the update takes.

Both directions everywhere: what must stay out stays out, and what must
not is still listed, alerted on, or recreated through Compose.
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import readouts                                          # noqa: E402
from container_store import LOCAL_HOST                   # noqa: E402
from monitor import ContainerMonitor                     # noqa: E402
from update_checker import UpdateChecker                 # noqa: E402

checks = {}
_TMP = tempfile.mkdtemp(prefix="ds-scope-")


def _done(rc):
    shutil.rmtree(_TMP, ignore_errors=True)
    sys.exit(rc)


def _res(rc=0, out="", err=""):
    return types.SimpleNamespace(returncode=rc, stdout=out, stderr=err)


# ── A19: a label read that lost one container keeps the others' ──────

def _entry(name, labels):
    return {"Name": "/" + name, "Config": {"Labels": labels}}


class LabelBackend:
    """`ps` lists what `rows` says; the batch `inspect` answers like the
    daemon did when a container went away in between: exit `rc`, the JSON
    of every container still there, the error on stderr."""

    name = LOCAL_HOST

    def __init__(self, rows, alive, rc, stdout=None):
        self.rows = rows
        self.alive = alive
        self.rc = rc
        self.stdout = stdout

    def run(self, args, timeout=None):
        if args[:1] == ["ps"]:
            return _res(0, "\n".join(f"{n}|{i}" for n, i in self.rows))
        if args[:2] == ["inspect", "--format"]:
            return _res(1, "", "no compose labels here")
        return _res(1, "", "unexpected")

    def inspect(self, refs, fmt=None, timeout=None):
        out = self.stdout
        if out is None:
            out = json.dumps([_entry(n, l) for n, l in self.alive])
        gone = [n for n in refs if n not in dict(self.alive)]
        err = "".join(f"error: no such object: {n}\n" for n in gone)
        return _res(self.rc, out, err)


def listing(rc, alive, stdout=None, exclude=()):
    c = UpdateChecker.__new__(UpdateChecker)
    c.config = types.SimpleNamespace(exclude_containers=list(exclude),
                                     debug=False, container_cli="docker")
    c._backend = LabelBackend(
        [("db", "postgres:16"), ("web", "nginx:1.27"), ("job", "alpine:3"),
         ("old", "redis:7")], alive, rc, stdout)
    said = []
    c._debug = lambda msg: said.append(msg)
    c._trace = lambda msg: None
    c._own_container_name = lambda: "docksentry"
    c._get_pinned = lambda: ()
    with contextlib.redirect_stdout(io.StringIO()):
        got = c.get_running_containers()
    return [x["name"] for x in got], said


ALIVE = [("db", {"docksentry.pin": "true"}),
         ("web", {}),
         ("old", {"docksentry.enable": "false"})]

# `job` was listed by `ps` and is gone by the time of the inspect.
names, said = listing(1, ALIVE)
checks["a container gone between ps and inspect (rc 1): the pin label "
       "of another still holds"] = "db" not in names
checks["…and so does enable=false on a third"] = "old" not in names
checks["…while a container without labels is still listed"] = "web" in names
checks["…and the log says which name was not answered, not that labels "
       "are off"] = (
    any("job" in s for s in said)
    and not any("will not apply" in s for s in said))
names, _ = listing(125, ALIVE)
checks["the same on Podman's exit code 125"] = (
    "db" not in names and "old" not in names and "web" in names)
# Counter-direction: an inspect that answers nothing usable still means
# no labels at all — that is the loud case, and stays as it was.
names, said = listing(1, ALIVE, stdout="")
checks["an inspect that fails with no JSON at all still says the labels "
       "are off this sweep"] = any("will not apply" in s for s in said)
names, said = listing(1, ALIVE, stdout="Error response from daemon: boom")
checks["…and so does one that prints something that is not JSON"] = any(
    "will not apply" in s for s in said)
# And the ordinary case is untouched.
names, said = listing(0, ALIVE + [("job", {})])
checks["a clean inspect: pin and enable=false hold, the rest is listed"] = (
    names == ["web", "job"] and not said)

# ── A10: the monitor takes the same wildcards as the update path ─────

def _c(status="running", code=0):
    return {"status": status, "health": "", "exit_code": code, "oom": False,
            "restarts": 0, "labels": {}, "started_at": ""}


def monitor_alerts(exclude, name):
    """Which containers a real tick alerts on when `name` and `web` exit
    with code 1, with EXCLUDE_CONTAINERS=`exclude`."""
    m = ContainerMonitor.__new__(ContainerMonitor)
    m.config = types.SimpleNamespace(monitor_enabled=True,
                                     exclude_containers=list(exclude))
    m.checker = types.SimpleNamespace(
        label_bool=UpdateChecker.label_bool,
        _own_container_name=lambda: "docksentry",
        _tail_logs=lambda n, lines=10: "")
    m._memory_snapshot = lambda top=3: ""
    m._ensure_watcher = lambda: None        # no event stream in here
    m.sent = []
    m.bot = types.SimpleNamespace(
        update_running=False, t=lambda key, **kw: key,
        send_message=lambda msg, **kw: m.sent.append(msg), notifier=None)
    m._prev = None
    m._last_sent = {}
    m._alert_streak = {}
    m._health_pending = {}
    m._alerted_unhealthy = set()
    m.snapshot = lambda: {name: _c(), "web": _c()}
    m.tick()
    m.snapshot = lambda: {name: _c("exited", 1), "web": _c("exited", 1)}
    with contextlib.redirect_stdout(io.StringIO()):
        events = m.tick() or []
    return sorted({e[1] for e in events})


for _pat in ("systemd-*", "systemd-?oo", "systemd-[f]oo"):
    _got = monitor_alerts([_pat], "systemd-foo")
    checks[f"EXCLUDE_CONTAINERS={_pat}: the monitor does not alert on "
           f"systemd-foo"] = _got == ["web"]
checks["…and the update path leaves out the same container"] = bool(
    listing(0, [("db", {}), ("web", {}), ("job", {}), ("old", {})],
            exclude=["d?"])[0] == ["web", "job", "old"])
checks["an exact name still works for the monitor, as before"] = (
    monitor_alerts(["systemd-foo"], "systemd-foo") == ["web"])
checks["a pattern that matches nothing leaves both alerts"] = (
    monitor_alerts(["mariadb-*"], "systemd-foo") == ["systemd-foo", "web"])

# ── A11: the dry run names the path the update takes ─────────────────

STOP = "compose pull refused by this test"


class UpdateBackend:
    name = LOCAL_HOST

    def __init__(self, host):
        self.name = host
        self.calls = []

    def run(self, args, timeout=None):
        self.calls.append(list(args))
        if args[:1] == ["compose"]:
            return _res(1, "", STOP)
        return _res(1, "", "not needed here")


def engine_path(u):
    """`"compose"` or `"standalone"`: what the real update does with `u`."""
    c = UpdateChecker.__new__(UpdateChecker)
    c.config = types.SimpleNamespace(debug=False, container_cli="docker",
                                     pull_timeout=60, docker_stop_timeout=10,
                                     monitor_only_containers=[], language="en")
    c._backend = UpdateBackend(u.get("host") or LOCAL_HOST)
    went = []
    c._would_kill_self = lambda n: False
    c.get_container_labels = lambda n: {}
    c._save_history = lambda *a, **k: None
    c._debug = lambda *a, **k: None
    c._trace = lambda *a, **k: None
    c._before_ref = lambda n, i: i
    c._get_image_created = lambda i: "2026-11-01"
    c._get_image_version_label = lambda i: ""
    c._fallback_loss_note = lambda: ""
    c._update_standalone = (
        lambda n, i, netns_name=None: went.append("standalone") or (True, "OK"))
    kw = {k: u[k] for k in u if k.startswith("compose_")}
    with contextlib.redirect_stdout(io.StringIO()):
        ok, msg = c.update_container(u["name"], u["image"], **kw)
    if went:
        return "standalone"
    if STOP in str(msg):
        return "compose"
    return f"neither ({msg})"


def preview_path(u):
    steps = readouts.dry_run(
        [u], store_for=lambda h: types.SimpleNamespace(get_groups=dict),
        is_major=lambda x: (False, "", ""))
    return "compose" if steps[0].compose_service else "standalone"


def _file(*parts):
    p = os.path.join(_TMP, *parts)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write("services: {}\n")
    return p


stack = os.path.join(_TMP, "stack")
one = _file("stack", "compose.yml")
two = _file("stack", "override.yml")
missing = os.path.join(_TMP, "nowhere", "compose.yml")


def row(cfile, cdir="", host=None, project="shop", service="web"):
    u = {"name": "web", "image": "nginx:1.27"}
    if host:
        u["host"] = host
    if project:
        u["compose_project"] = project
    if service:
        u["compose_service"] = service
    if cfile is not None:
        u["compose_file"] = cfile
    if cdir:
        u["compose_dir"] = cdir
    return u


ROWS = {
    "an absolute file that is there": (row(one, stack), "compose"),
    "an absolute file that is not": (row(missing, stack), "standalone"),
    "a multi-file label, both there": (row(f"{one},{two}", stack), "compose"),
    "a multi-file label, one missing":
        (row(f"{one},{missing}", stack), "standalone"),
    "a relative label against its working_dir": (row("compose.yml", stack),
                                                 "compose"),
    "a relative label with no working_dir": (row("ds-f5-nowhere.yml"),
                                             "standalone"),
    "a remote host whose path happens to exist here":
        (row(one, stack, host="nas"), "standalone"),
    "a remote host, path missing here":
        (row(missing, stack, host="nas"), "standalone"),
    "no Compose labels at all": (row(None, project=None, service=None),
                                 "standalone"),
    "a project without a service": (row(one, stack, service=None),
                                    "standalone"),
    "a project without a file label": (row(None, stack), "standalone"),
}

for label, (u, want) in ROWS.items():
    _eng = engine_path(u)
    _pre = preview_path(u)
    checks[f"dry run = update: {label} ({_eng})"] = _pre == _eng
    checks[f"…and that is {want}: {label}"] = _eng == want
    if _pre != _eng:
        print(f"      → {label}: dry run says {_pre}, update goes {_eng}")

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
_done(1 if bad else 0)
