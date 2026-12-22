#!/usr/bin/env python3
"""A recreated container keeps its GPU (#62's neighbour).

The owner's `ollama`, deployed from a Portainer stack with a GPU, was
updated by Docksentry — and the recreate dropped `DeviceRequests`. The
NVIDIA runtime therefore never injected `nvidia-smi` into the new
container, his healthcheck probes exactly that binary, and every update
failed and rolled back, forever. The rollback was the only thing that
kept him off CPU inference.

The comment in the skip list said "may add in a future release if
requested". His server requested.

**Honesty about the test basis:** this development machine has no GPU,
so every shape here comes from Docker's documentation of what
`docker run --gpus …` writes into `HostConfig.DeviceRequests`, not from
a live NVIDIA box. The owner's ollama is the live verification, with
the rollback as the net.

The flag's value is CSV to Docker's own parser, so a field that itself
contains commas — a device list, a capability list — must arrive as a
quoted CSV field: literal double quotes inside the argv element. That
is not shell quoting (we exec without a shell); the quotes are part of
the value.
"""

import os
import sys
import types

import srcslice

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from update_checker import UpdateChecker as U  # noqa: E402

checks = {}

G = U._gpus_args

# ── the four shapes `docker run` documents ───────────────────────────
checks["--gpus all round-trips byte for byte"] = G(
    [{"Driver": "nvidia", "Count": -1, "DeviceIDs": None,
      "Capabilities": [["gpu"]], "Options": {}}]) == ["--gpus", "all"]
checks["…also when the driver field is empty"] = G(
    [{"Driver": "", "Count": -1, "Capabilities": [["gpu"]]}]) == ["--gpus", "all"]
checks["a count survives as a count"] = G(
    [{"Count": 2, "Capabilities": [["gpu"]]}]) == ["--gpus", "count=2"]
checks["one device needs no quoting"] = G(
    [{"Count": 0, "DeviceIDs": ["GPU-uuid1"], "Capabilities": [["gpu"]]}]
) == ["--gpus", "device=GPU-uuid1"]
checks["a device list is a quoted CSV field"] = G(
    [{"Count": 0, "DeviceIDs": ["0", "1"], "Capabilities": [["gpu"]]}]
) == ["--gpus", '"device=0,1"']
checks["extra capabilities are quoted and keep gpu first"] = G(
    [{"Count": -1, "Capabilities": [["gpu", "utility", "compute"]]}]
) == ["--gpus", 'count=all,"capabilities=gpu,compute,utility"']
checks["a non-nvidia driver is named"] = "driver=custom" in " ".join(G(
    [{"Driver": "custom", "Count": 1, "Capabilities": [["gpu"]]}]))

# ── what must produce nothing ────────────────────────────────────────
checks["no DeviceRequests, no flag"] = G(None) == [] and G([]) == []
checks["a malformed entry produces nothing rather than garbage"] = G(
    ["not a dict"]) == []
# `--gpus` is a single-value flag; a second request has no CLI spelling.
# Emitting half of one silently would be this bug all over again — the
# audit reports it instead.
checks["two requests are not squeezed into one flag"] = G(
    [{"Count": -1}, {"Count": 1}]) == []

# ── wired into the recreate, not just written next to it ─────────────
src = open(os.path.join(os.path.dirname(__file__), "..", "app",
                        "update_checker.py"), encoding="utf-8").read()
body = srcslice.section(src, "def _build_run_args", "\n    def ",
                        label="update_checker.py: _build_run_args")
checks["the recreate carries the flag"] = (
    body is not None and '_gpus_args(host.get("DeviceRequests"))' in body)

# The full path: an inspect dict with a GPU goes in, --gpus comes out.
inspect = {
    "Config": {"Image": "ollama/ollama", "Env": [], "Labels": {}},
    "HostConfig": {"DeviceRequests": [{"Driver": "nvidia", "Count": -1,
                                       "Capabilities": [["gpu"]]}],
                   "RestartPolicy": {"Name": "unless-stopped"},
                   "NetworkMode": "bridge", "Binds": []},
    "NetworkSettings": {"Networks": {}},
    "Name": "/ollama",
}
args = U._build_run_args(inspect, "ollama/ollama:latest", "ollama")
joined = " ".join(args)
checks["end to end: the rebuilt run has the GPU"] = "--gpus all" in joined
checks["…and still the rest of its config"] = "--restart" in joined

# ── the audit no longer keeps the skip list to itself ────────────────
checks["DeviceRequests is honoured now"] = (
    "DeviceRequests" in U._HONORED_HOSTCONFIG)
checks["…and out of the silent-skip list"] = (
    "DeviceRequests" not in U._SKIPPED_HOSTCONFIG)

c = U.__new__(U)
c.config = types.SimpleNamespace(debug=False)
c._debug = lambda *a, **k: None
findings = c._audit_inspect_coverage({
    "HostConfig": {"DeviceCgroupRules": ["c 189:* rmw"],
                   "StorageOpt": {"size": "20G"}},
    "Config": {},
})
checks["a set-but-skipped field is reported, not silent"] = (
    "DeviceCgroupRules" in (findings.get("host_dropped") or []))
checks["…all of them"] = "StorageOpt" in (findings.get("host_dropped") or [])
findings2 = c._audit_inspect_coverage({"HostConfig": {}, "Config": {}})
checks["an unset skip-field is not noise"] = not findings2.get("host_dropped")

# And both front ends render the new section.
tsrc = open(os.path.join(os.path.dirname(__file__), "..", "app",
                         "telegram_bot.py"), encoding="utf-8").read()
dsrc = open(os.path.join(os.path.dirname(__file__), "..", "app",
                         "discord_bot.py"), encoding="utf-8").read()
# The sections are the core's (`readouts.audit_report`) since the
# read-only answers moved there; both fronts render every section it
# hands them, through the same key (#63).
import readouts  # noqa: E402
_rep = readouts.audit_report({"host_dropped": ["DeviceCgroupRules"]})
checks["the core reports the skipped section"] = (
    [s.key for s in _rep.sections] == ["audit_section_dropped"])
checks["Telegram's /audit shows it"] = "for section in report.sections" in (
    srcslice.section(tsrc, "    def _cmd_audit", "\n    def ",
                     label="telegram_bot.py: _cmd_audit") or "")
checks["…and Discord's"] = "for section in report.sections" in (
    srcslice.section(dsrc, "    def _cmd_audit", "\n    def ",
                     label="discord_bot.py: _cmd_audit") or "")

# ═══ Docker's own defaults are not findings ══════════════════════════
# The owner ran /audit against a stock ollama and got four findings —
# all four of them values Docker writes into EVERY container unasked:
# CgroupnsMode "private", ConsoleSize [0,0], and the standard
# MaskedPaths/ReadonlyPaths lists. Measured on a plain nginx here: same
# four. An audit that reports what Docker does to everything is an
# audit people learn to ignore, which is the defect the section was
# built to fix.
stock = {"HostConfig": {"CgroupnsMode": "private", "ConsoleSize": [0, 0],
                        "MaskedPaths": ["/proc/acpi", "/proc/asound"],
                        "ReadonlyPaths": ["/proc/bus"]}, "Config": {}}
f = c._audit_inspect_coverage(stock)
checks["a stock container audits clean"] = (
    not f["host_unknown"] and not f["host_dropped"])

# MaskedPaths/ReadonlyPaths are DERIVED: Docker computes them from
# --privileged and --security-opt, both of which the recreate carries,
# so the recreated container gets the same values recomputed. They are
# not lost, and saying they would be was wrong.
checks["derived path lists are never reported"] = (
    "MaskedPaths" in U._HONORED_HOSTCONFIG
    and "ReadonlyPaths" in U._HONORED_HOSTCONFIG)

# An explicit --cgroupns host is a real choice and is now carried…
gargs = " ".join(U._build_run_args(
    {"Config": {"Image": "x", "Env": [], "Labels": {}},
     "HostConfig": {"CgroupnsMode": "host", "NetworkMode": "bridge",
                    "RestartPolicy": {"Name": "no"}},
     "NetworkSettings": {"Networks": {}}, "Name": "/x"}, "x:1", "x"))
checks["an explicit cgroupns host survives the recreate"] = (
    "--cgroupns host" in gargs)
# …while the default mode adds no flag.
pargs = " ".join(U._build_run_args(
    {"Config": {"Image": "x", "Env": [], "Labels": {}},
     "HostConfig": {"CgroupnsMode": "private", "NetworkMode": "bridge",
                    "RestartPolicy": {"Name": "no"}},
     "NetworkSettings": {"Networks": {}}, "Name": "/x"}, "x:1", "x"))
checks["…and the default mode stays flagless"] = "--cgroupns" not in pargs

# A genuinely skipped, genuinely set field still shows.
f2 = c._audit_inspect_coverage(
    {"HostConfig": {"DeviceCgroupRules": ["c 189:* rmw"]}, "Config": {}})
checks["a real skipped field is still reported"] = (
    f2["host_dropped"] == ["DeviceCgroupRules"])

# And the "please open an issue" line belongs under unknown fields only
# — the skip section is policy, not a coverage gap.
from telegram_bot import TelegramBot  # noqa: E402
_a = srcslice.method_source(TelegramBot, "_cmd_audit",
                            label="telegram_bot.py: _cmd_audit")
checks["the issue-plea is gated on unknown findings"] = srcslice.in_order(
    _a, "if report.unknown:", "audit_footer")
checks["…and a skipped field alone is not unknown"] = (
    readouts.audit_report({"host_dropped": ["DeviceCgroupRules"]}).unknown
    is False)

# ═══ Podman's own annotations are not findings ════════════════════════
# On Podman 5 every normal update logged "[audit] HostConfig.Annotations
# is non-default but not restored on recreate — please report". Measured
# on Podman 5.8.9 through the Docker-compatible API (throwaway container,
# 22.12.2026): a container that was started once carries four annotations
# nobody set, and one more per flag such as --init or --privileged, or the
# pod it is in. One that was only created has none (null).
_PODMAN5 = {"io.container.manager": "libpod",
            "org.opencontainers.image.stopSignal": "15",
            "org.systemd.property.KillSignal": "15",
            "org.systemd.property.TimeoutStopUSec": "uint64 10000000"}
_said = []
c._debug = lambda *a, **k: _said.append(" ".join(str(x) for x in a))


def _annotated(extra=None):
    del _said[:]
    return c._audit_inspect_coverage(
        {"HostConfig": {"Annotations": dict(_PODMAN5, **(extra or {}))},
         "Config": {}})


f = _annotated()
checks["a plain Podman 5 container audits clean: its own annotations are "
       "no finding"] = not f["host_unknown"] and not f["host_dropped"]
checks["…and no 'please report' line is logged for them"] = not any(
    "Annotations" in ln for ln in _said)
for _key, _val in (("io.podman.annotations.init", "TRUE"),
                   ("io.podman.annotations.autoremove", "TRUE"),
                   ("io.podman.annotations.privileged", "TRUE"),
                   ("io.podman.annotations.publish-all", "TRUE"),
                   ("io.podman.annotations.label", "disable"),
                   ("io.podman.annotations.seccomp", "unconfined"),
                   ("io.podman.annotations.cid-file", "/tmp/cid.txt"),
                   ("io.kubernetes.cri-o.SandboxID", "a7" * 32)):
    f = _annotated({_key: _val})
    checks[f"…nor is the one Podman writes for a flag or a pod "
           f"({_key})"] = not f["host_unknown"] and not f["host_dropped"]
f = _annotated({"foo": "bar"})
checks["an annotation somebody set is not carried, and /audit says so "
       "under 'skipped on purpose'"] = f["host_dropped"] == ["Annotations"]
checks["…not as a field nobody has looked at: no 'please report'"] = (
    not f["host_unknown"] and not any("Annotations" in ln for ln in _said))
f = c._audit_inspect_coverage(
    {"HostConfig": {"Annotations": {"my.key": "v"}}, "Config": {}})
checks["…the same on Docker, where nothing else is in the field"] = (
    f["host_dropped"] == ["Annotations"] and not f["host_unknown"])
del _said[:]
f = c._audit_inspect_coverage(
    {"HostConfig": {"Annotations": None, "SomethingNew": {"a": 1}},
     "Config": {}})
checks["…other way: a field nobody knows is still reported, with the "
       "line"] = (
    f["host_unknown"] == ["SomethingNew"]
    and any("HostConfig.SomethingNew" in ln and "please report" in ln
            for ln in _said))
c._debug = lambda *a, **k: None

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}")
print("FAIL" if failed else "PASS")
sys.exit(1 if failed else 0)
