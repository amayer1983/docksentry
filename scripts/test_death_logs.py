#!/usr/bin/env python3
"""A crash/restart alert shows the lines before the death (#66).

The alert is built after the restart policy has brought the container
back, and `docker logs --tail 10` has no notion of time: on a container
that prints a start-up block, the "Last logs" were the new run's
start-up (reported by @NotRetarded on 06.12.2026, measured on a
throwaway container the same way). The tail is now cut at
`State.FinishedAt`; where that cannot be done, the label says so.

This file is the part that needs no daemon: the alert text, the cut, the
fallbacks and the argv. `test_death_logs_live.py` runs it against a real
Docker and a real Podman.
"""
import os
import subprocess
import sys
import types

_APP = (os.path.abspath(sys.argv[sys.argv.index("--app") + 1])
        if "--app" in sys.argv
        else os.path.join(os.path.dirname(__file__), "..", "app"))
sys.path.insert(0, _APP)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from container_backend import ContainerBackend              # noqa: E402
from monitor import ContainerMonitor                         # noqa: E402
from update_checker import UpdateChecker                     # noqa: E402

checks = {}
R = types.SimpleNamespace


def res(rc=0, out="", err=""):
    return R(returncode=rc, stdout=out, stderr=err)


# ── the death time, in the two formats the runtimes print ────────────────
S = getattr(UpdateChecker, "_death_stamp", lambda raw: "missing")
checks["docker FinishedAt: +50 ms, UTC, microseconds"] = (
    S("2026-12-08T15:36:33.286581889Z") == "2026-12-08T15:36:33.336581Z")
checks["podman FinishedAt (+0100 CET) is converted to UTC"] = (
    S("2026-12-08 16:37:21.060577822 +0100 CET")
    == "2026-12-08T15:37:21.110577Z")
checks["podman's monotonic suffix does not matter"] = (
    S("2026-12-08 16:37:21.060577822 +0100 CET m=+12.3")
    == "2026-12-08T15:37:21.110577Z")
checks["a container that never died has no cut"] = (
    S("0001-01-01T00:00:00Z") is None)
checks["empty and unreadable give no cut"] = (
    S("") is None and S(None) is None and S("later") is None)

# ── the argv ─────────────────────────────────────────────────────────────
seen = []


class Echo(ContainerBackend):
    cli_binary = "echo"

    def run(self, args, **kw):
        seen.append(list(args))
        return res()


try:
    Echo().logs("web", tail=10, until="2026-12-08T15:36:33.336581Z")
except TypeError:
    seen.append(["no until"])
Echo().logs("web", tail=10)
checks["logs() passes --until before the name"] = (
    seen[0] == ["logs", "--tail", "10", "--until",
                "2026-12-08T15:36:33.336581Z", "web"])
checks["logs() without until is the old argv"] = (
    seen[1] == ["logs", "--tail", "10", "web"])


# ── _tail_logs_before_death ──────────────────────────────────────────────
def checker(finished="2026-12-08T15:36:33.286581889Z", inspect_rc=0,
            until_rc=0, raise_inspect=False):
    log = []

    def inspect(name, *, fmt=None, timeout=None):
        log.append(("inspect", name, fmt))
        if raise_inspect:
            raise subprocess.SubprocessError("boom")
        return res(inspect_rc, finished + "\n")

    def logs(name, *, tail=None, timeout=None, until=None):
        log.append(("logs", name, until, tail))
        if until is not None and until_rc != 0:
            return res(until_rc, "", "Error: parsing --until")
        if until is not None:
            return res(0, "BEFORE-DEATH\n")
        return res(0, "BEFORE-DEATH\nNEW-RUN\n")

    u = UpdateChecker.__new__(UpdateChecker)
    u._backend = R(inspect=inspect, logs=logs)
    u._collapse_repeats = lambda s: s
    return u, log


u, log = checker()
text, bounded = u._tail_logs_before_death("web", lines=10)
checks["cut at the death: text and bounded"] = (
    text == "BEFORE-DEATH" and bounded is True)
checks["the cut is asked of the same container, as FinishedAt"] = (
    log[0] == ("inspect", "web", "{{.State.FinishedAt}}")
    and log[1][:3] == ("logs", "web", "2026-12-08T15:36:33.336581Z"))

u, log = checker(finished="0001-01-01T00:00:00Z")
text, bounded = u._tail_logs_before_death("web")
checks["never died: unbounded tail, reported as not bounded"] = (
    text == "BEFORE-DEATH\nNEW-RUN" and bounded is False
    and [x[0] for x in log] == ["inspect", "logs"])

u, log = checker(inspect_rc=1)
text, bounded = u._tail_logs_before_death("web")
checks["inspect refused: unbounded fallback"] = (
    bounded is False and "NEW-RUN" in text)

u, log = checker(raise_inspect=True)
text, bounded = u._tail_logs_before_death("web")
checks["inspect raising: unbounded fallback, no exception"] = (
    bounded is False and "NEW-RUN" in text)

u, log = checker(until_rc=125)
text, bounded = u._tail_logs_before_death("web")
checks["--until refused: unbounded fallback, error text not shown"] = (
    bounded is False and "NEW-RUN" in text and "parsing" not in text)

u, log = checker(until_rc=125)
checks["--until refused with none_on_error: still the tail"] = (
    u._tail_logs_before_death("web", none_on_error=True)[0] is not None)

# ── the alert text ───────────────────────────────────────────────────────


def monitor(before):
    m = ContainerMonitor.__new__(ContainerMonitor)
    m.config = R(monitor_enabled=True, exclude_containers=[])
    calls = []
    m.checker = R(
        label_bool=UpdateChecker.label_bool,
        _own_container_name=lambda: "docksentry",
        _tail_logs=lambda name, lines=10: calls.append("plain") or "PLAIN-TAIL",
        _tail_logs_before_death=lambda name, lines=10, none_on_error=False:
            calls.append("death") or before,
    )
    m._memory_snapshot = lambda top=3: ""
    m._resources_for = lambda kind, name: {}
    m.bot = R(update_running=False, t=lambda key, **kw: key,
              send_message=lambda msg, **kw: m.sent.append(msg),
              notifier=None)
    m.sent = []
    m._calls = calls
    return m


def alert(kind, before):
    m = monitor(before)
    m._notify(kind, "web", {"code": 137, "count": 3, "when": "10:00:00"},
              resources={})
    return m.sent[-1], m._calls


msg, calls = alert("crash_restart", ("OLD-LINES", True))
checks["crash_restart: tail from before the death, plain label"] = (
    "\nLast logs:\n```\nOLD-LINES\n```" in msg and calls == ["death"])

msg, calls = alert("crash_restart", ("MIXED", False))
checks["crash_restart that could not be cut says so"] = (
    "could not be cut at the death" in msg and "after the restart" in msg
    and "MIXED" in msg)
checks["the plain label does not appear when it could not be cut"] = (
    "\nLast logs:\n" not in msg)

for kind in ("exited", "oom"):
    msg, calls = alert(kind, ("OLD-LINES", True))
    checks[f"{kind}: cut at the death too"] = (
        calls == ["death"] and "OLD-LINES" in msg)
    msg, calls = alert(kind, ("OLD-LINES", False))
    checks[f"{kind}: uncut tail keeps the plain label (still stopped)"] = (
        "\nLast logs:\n" in msg and "could not be cut" not in msg)

msg, calls = alert("unhealthy", ("OLD-LINES", True))
checks["unhealthy is no death: the tail stays as it was"] = (
    calls == ["plain"] and "PLAIN-TAIL" in msg)

# ── the mass-death file ──────────────────────────────────────────────────
m = monitor(("OLD-LINES", True))
body = m._mass_log_file([("crash_restart", "web", {"code": 137})])
checks["mass file: cut tail, no warning"] = (
    "OLD-LINES" in body and "could not be cut" not in body)
m = monitor(("MIXED", False))
body = m._mass_log_file([("crash_restart", "web", {"code": 137})])
checks["mass file: uncut crash_restart carries the warning"] = (
    "could not be cut" in body and "MIXED" in body)
m = monitor((None, True))
body = m._mass_log_file([("exited", "web", {"code": 1})])
checks["mass file: failed fetch still reads as unreachable"] = (
    "host unreachable" in body)

# Docker applies --tail before --until: a long new run empties the tail.
# The stand-in models that; the cut must not ask for a tail.
# `until_first` is the other order: Podman's journald driver applies
# --until before --tail (measured on Podman 4.9.3); its k8s-file and
# Docker's json-file apply the tail first.
def docker_like(old_lines, new_lines, until_first=False):
    def logs(name, *, tail=None, timeout=None, until=None):
        allv = ["old%d" % i for i in range(old_lines)] + \
               ["new%d" % i for i in range(new_lines)]
        if until_first and until is not None:
            allv = [x for x in allv if x.startswith("old")]
        if tail is not None:
            allv = allv[-tail:]
        if until is not None:
            allv = [x for x in allv if x.startswith("old")]
        return res(0, "".join(x + "\n" for x in allv))
    u = UpdateChecker.__new__(UpdateChecker)
    u._backend = R(inspect=lambda name, *, fmt=None, timeout=None:
                   res(0, "2026-12-08T15:36:33.286581889Z\n"), logs=logs)
    u._collapse_repeats = lambda s: s
    return u


text, bounded = docker_like(30, 50)._tail_logs_before_death("web", lines=10)
checks["new run longer than the tail: the old lines are still there"] = (
    bounded is True and text.splitlines() == ["old%d" % i
                                              for i in range(20, 30)])
text, _ = docker_like(3, 50)._tail_logs_before_death("web", lines=10)
checks["fewer old lines than the tail: all of them"] = (
    text.splitlines() == ["old0", "old1", "old2"])
text, _ = docker_like(0, 50)._tail_logs_before_death("web", lines=10)
checks["the old run printed nothing: empty, not new lines"] = (text == "")

# The cut must not read the whole log: a json-file log has no size limit
# by default, and reading 3 million lines up to the death took 10 s and
# 532 MB (my measurement by hand, not repeated here). The stand-in
# records every tail it is asked for.
def docker_sized(old_lines, new_lines):
    asked = []
    inner = docker_like(old_lines, new_lines)
    real = inner._backend.logs

    def logs(name, *, tail=None, timeout=None, until=None):
        asked.append((tail, until is not None))
        return real(name, tail=tail, timeout=timeout, until=until)
    inner._backend.logs = logs
    return inner, asked


u, asked = docker_sized(30, 5000)
text, bounded = u._tail_logs_before_death("web", lines=10)
checks["a long new run: the window grows until the old lines show"] = (
    bounded is True and text.splitlines() == ["old%d" % i
                                              for i in range(20, 30)])
checks["the cut never asks for the whole log"] = (
    all(t is not None for t, _ in asked) and max(t for t, _ in asked)
    <= 100000)
u, asked = docker_sized(30, 3)
u._tail_logs_before_death("web", lines=10)
checks["a short new run: one small window is enough"] = (
    [t for t, cut in asked if cut] == [200])
u, asked = docker_sized(30, 150000)
text, bounded = u._tail_logs_before_death("web", lines=10)
checks["a new run beyond the window: unbounded tail, labelled as such"] = (
    bounded is False and "new149999" in text)

# The same cut against a driver that applies --until first (Podman's
# journald): a short old run behind a long new one, a long old run, and
# no old lines at all. The answer is the same as in the other order.
for _old, _new in ((30, 5000), (3, 5000), (500, 50), (0, 50), (30, 3)):
    for _first in (False, True):
        _t, _b = docker_like(_old, _new, until_first=_first)\
            ._tail_logs_before_death("web", lines=10)
        _want = ["old%d" % i for i in range(max(0, _old - 10), _old)]
        checks[f"old {_old} / new {_new}, "
               f"{'until' if _first else 'tail'} applied first: the last "
               f"old lines, none of the new run"] = (
            _t.splitlines() == _want and _b is True
            and "new" not in _t)

# A log line that is not UTF-8 (Docker's `local` driver and Podman keep
# the raw bytes) must not cost the whole section.
import tempfile
with tempfile.TemporaryDirectory() as d:
    fake = os.path.join(d, "fakecli")
    with open(fake, "w") as f:
        f.write("#!/bin/sh\nprintf 'before \\377 byte\\nlast line\\n'\n")
    os.chmod(fake, 0o755)

    class Raw(ContainerBackend):
        cli_binary = fake
    try:
        r = Raw().logs("web", tail=10)
        out = r.stdout
    except ValueError as e:
        out = "raised: %s" % e
checks["a byte that is not UTF-8 is replaced, not raised"] = (
    out == "before \ufffd byte\nlast line\n")

# ── an oom that is already running again ─────────────────────────────────
m = monitor(("MIXED", False))
m._notify("oom", "web", {"code": 137, "restarted": True}, resources={})
checks["oom after a restart that could not be cut says so"] = (
    "could not be cut at the death" in m.sent[-1])
m = monitor(("MIXED", False))
m._notify("oom", "web", {"code": 137}, resources={})
checks["oom of a container that stays down keeps the plain label"] = (
    "\nLast logs:\n" in m.sent[-1])
m = monitor(("MIXED", False))
body = m._mass_log_file([("oom", "web", {"code": 137, "restarted": True})])
checks["mass file: an oom after a restart carries the warning"] = (
    "could not be cut" in body)

_prev = {"status": "running", "restarts": 1, "oom": False,
         "exit_code": 0, "health": ""}
_up = ContainerMonitor.diff(
    {"a": _prev}, {"a": dict(_prev, restarts=2, oom=True, exit_code=137)})
_down = ContainerMonitor.diff(
    {"a": _prev}, {"a": dict(_prev, status="exited", oom=True,
                             exit_code=137)})
checks["the detector marks an oom that came with a restart"] = (
    _up and _up[0][2].get("restarted") is True)
checks["...and not one where the container stayed down"] = (
    _down and not _down[0][2].get("restarted"))

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
