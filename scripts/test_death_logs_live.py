#!/usr/bin/env python3
"""The crash alert's "Last logs", against a real Docker and a real Podman.

Measured 08.12.2026 on a throwaway container that prints distinct lines
before it dies and again when it starts: after the restart, an unbounded
`logs --tail` returns the new run's lines. The alert is built after the
restart, so that is what @NotRetarded saw (#66). This drives the real
`ContainerMonitor._notify` and the real `UpdateChecker` against a real
runtime and asks what the alert contains.

Docker restarts the container itself (`--restart=always`); the Podman
here does not restart on a policy without its service, so the second run
is a `podman start`, which leaves the same state: dead once, running
again, FinishedAt of the first run. Never touches a container called
docksentry. `--app DIR` runs it against another tree's app/.
"""
import os
import subprocess
import sys
import time
import types

_APP = (os.path.abspath(sys.argv[sys.argv.index("--app") + 1])
        if "--app" in sys.argv
        else os.path.join(os.path.dirname(__file__), "..", "app"))
sys.path.insert(0, _APP)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import livefixture as lf  # noqa: E402

from container_backend import DockerBackend, PodmanBackend  # noqa: E402
from monitor import ContainerMonitor                          # noqa: E402
from update_checker import UpdateChecker                      # noqa: E402

checks = {}
if not (lf.daemon_available("docker") or lf.daemon_available("podman")):
    lf.skip("neither docker nor podman is usable here", checks)

# The new run prints 30 lines, more than the tail of 10: Docker applies
# --tail before --until, so a short new run would hide that.
# The old run ends with 137, as a kill would. `kill -9 $$` does not do
# that inside a container whose shell is pid 1: measured, it exits 0, and
# a bounded `on-failure` policy then does not bring it back.
SCRIPT = ("if [ -f /tmp/seen ]; then echo NEW-RUN-START; "
          "for i in $(seq 1 30); do echo NEW-RUN-$i; done; "
          "echo NEW-RUN-READY; "
          "sleep 300; else touch /tmp/seen; "
          "printf 'weeks ago \\377 byte\\n'; echo OLD-LINE-ONE; "
          "echo OLD-LINE-TWO; echo OLD-ERR >&2; sleep 1; echo OLD-LAST; "
          "exit 137; fi")


def state(cli, name):
    r = subprocess.run([cli, "inspect", "--format",
                        "{{.State.Status}}|{{.RestartCount}}", name],
                       capture_output=True, text=True)
    return (r.stdout or "").strip()


def alert_for(cli, backend, name):
    u = UpdateChecker.__new__(UpdateChecker)
    u._backend = backend
    m = ContainerMonitor.__new__(ContainerMonitor)
    m.config = types.SimpleNamespace(monitor_enabled=True,
                                     exclude_containers=[])
    m.checker = u
    m._memory_snapshot = lambda top=3: ""
    m._resources_for = lambda kind, n: {}
    m.sent = []
    m.bot = types.SimpleNamespace(
        update_running=False, t=lambda key, **kw: key,
        send_message=lambda msg, **kw: m.sent.append(msg), notifier=None)
    m._notify("crash_restart", name,
              {"code": 137, "count": 1, "when": "10:00:00"}, resources={})
    return m.sent[-1]


def run_one(cli, backend, label, restart_policy, log_driver=None):
    name = lf.name(f"ds-deathlogs-{cli}")
    lf.rm(name, cli=cli)
    try:
        args = ["run", "-d", "--name", name]
        if restart_policy:
            args.append("--restart=on-failure:3")
        if log_driver:
            # `local` and Podman's journald keep a byte that is not UTF-8
            # as it is; json-file replaces it. One such byte used to cost
            # the whole "Last logs" section.
            args += ["--log-driver", log_driver]
        args += ["docker.io/library/alpine", "sh", "-c", SCRIPT]
        lf.start(args, cli=cli, checks=checks)
        deadline = time.time() + 40
        if restart_policy:
            while time.time() < deadline:
                st = state(cli, name).split("|")
                if st[0] == "running" and st[-1] not in ("0", ""):
                    break
                time.sleep(0.5)
        else:
            while time.time() < deadline and \
                    not state(cli, name).startswith("exited"):
                time.sleep(0.5)
            subprocess.run([cli, "start", name], capture_output=True)
        time.sleep(1.5)       # the new run has printed by now
        raw = subprocess.run([cli, "logs", name], capture_output=True,
                             text=True, errors="replace")
        mixed = (raw.stdout or "") + (raw.stderr or "")
        checks[f"{label}: setup — the plain log holds both runs"] = (
            "NEW-RUN-READY" in mixed and "OLD-LAST" in mixed)
        msg = alert_for(cli, backend, name)
        checks[f"{label}: the alert shows the lines before the death"] = (
            "OLD-LAST" in msg and "OLD-LINE-ONE" in msg)
        checks[f"{label}: both streams of the old run are there"] = (
            "OLD-ERR" in msg)
        checks[f"{label}: the new run's start-up is not in it"] = (
            "NEW-RUN" not in msg)
        checks[f"{label}: the label is the plain one"] = (
            "\nLast logs:\n" in msg)
    finally:
        lf.rm(name, cli=cli)


if lf.daemon_available("docker"):
    run_one("docker", DockerBackend(), "docker", True)
    run_one("docker", DockerBackend(), "docker local driver", True,
            log_driver="local")
if lf.daemon_available("podman"):
    run_one("podman", PodmanBackend(), "podman", False)

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
