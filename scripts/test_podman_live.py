#!/usr/bin/env python3
"""Podman against a REAL podman, including a remote endpoint (#7, #23).

Every Podman fix so far (#43, #48, #49, #50) was made from bug reports
without a Podman to try them on. This is the test bed that was missing.

Two things it pins down:

  * `PodmanBackend` really drives the `podman` binary, and
  * `RemoteBackend(cli_binary="podman")` reaches a remote Podman service
    over the flag we emit.

That second one matters more than it looks: `podman --help` documents
`--url` and `-c/--connection` but NOT `-H`. Podman 4.9.3 happens to accept
`-H` as an undocumented alias, which is exactly the kind of thing that
disappears in a later release — so we emit `--url` and this test is what
tells us if that ever stops working.

Since v2.4.0 it also drives a real **recreate**, because everything above
is plumbing and plumbing was never the problem. Three differences between
Podman's inspect output and Docker's each broke `_build_run_args` outright
— a numeric `StopSignal` (on 4.x; see `test_podman_recreate.py` for what
5.0.0 changed and what survived it), `Runtime: "oci"`, and a pod member whose
`NetworkMode` reads `container:<infra-id>` — which means no Podman user
ever had a successful update from this code, and this file could not have
said so, because it only ever checked that `ps` worked.

Skips cleanly when podman isn't installed.
"""
import os
import shutil
import subprocess
import types
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import livefixture as lf  # noqa: E402

from container_backend import PodmanBackend, RemoteBackend   # noqa: E402

# Presence is not usability, and this asked only about presence:
# `shutil.which` says yes for a binary that cannot reach its service.
# `daemon_available` asks `podman info`, which is closer to the question
# this file depends on.
#
# An earlier version of this comment said a hosted runner has "no
# working rootless setup". That was a reading of the red CI run on
# 16.11.2026, not a measurement, and the measurement since says
# otherwise: the CI run of 17.11.2026 (20:37 UTC) reports podman_live
# "ok, 16 checks" on ubuntu-latest, so podman there answers, starts
# containers and accepts the rebuilt command. What made 16.11. red is
# below.
if not lf.daemon_available("podman"):
    print("SKIP: no usable podman here")
    sys.exit(0)

# …and `info` answering is not the same as a container starting, so a
# smoke run asks that directly; it costs one `true`.
#
# This used to say the runner "refused every container with `crun:
# cannot set memory swappiness with cgroupv2`". It did not refuse every
# container. The flag in that message is one Docksentry emits, not one
# `podman run … true` carries: the rebuilt command in the recreate below
# had it, because the cgroup probe read every podman host as v1 (fixed
# in cd8f6b6). The run that died there was that recreate, in the
# rollback after it. Measured: after that fix, the same runner passes
# all 16 checks including the smoke run. Inferred, not measured: the
# smoke run was never what failed on 16.11.
_smoke = subprocess.run(
    ["podman", "run", "--rm", "alpine:3.19", "true"],
    capture_output=True, text=True)
if _smoke.returncode != 0:
    _why = (_smoke.stderr or _smoke.stdout or "").strip().splitlines()
    print("SKIP: podman cannot start a container here — "
          + (_why[-1][:160] if _why else "no reason given"))
    sys.exit(0)

checks = {}
# Per-run, all of it. The port was a constant that this file binds, the
# stored connection is per-user state in `containers.conf`, and the pod
# and container names are force-removed on the way in — so a second run
# could not bind 8791, reported the remote transport broken, and pulled
# the first run's connection and pod out from under it.
PORT = lf.free_port()
ENDPOINT = f"tcp://127.0.0.1:{PORT}"

# ── local podman ─────────────────────────────────────────────────────
pb = PodmanBackend()
# Installed is not the same as working. The guard above only asked
# whether the binary is on PATH, so a podman that cannot reach its own
# service — no rootless setup, no `/run/user/<uid>` — produced red
# checks saying Docksentry's podman support is broken. A refusal here
# is the machine, and it says so.
_probe = pb.version(fmt="{{.Client.Version}}", timeout=30)
if _probe.returncode != 0:
    lf.skip("podman is installed but will not answer — "
            f"{(_probe.stderr or '').strip().splitlines()[-1][:160]
               if (_probe.stderr or '').strip() else 'no reason given'}")

r = _probe
checks["local podman answers through the backend"] = (
    r.returncode == 0 and r.stdout.strip() != "")
checks["ps works locally"] = pb.ps(fmt="{{.Names}}", timeout=30).returncode == 0

# ── the endpoint flag we emit is the documented one ──────────────────
rb = RemoteBackend(ENDPOINT, name="podbox", cli_binary="podman")
checks["podman remote uses --url, not -H"] = rb.global_args == ("--url", ENDPOINT)
checks["docker remote still uses -H"] = (
    RemoteBackend(ENDPOINT, cli_binary="docker").global_args == ("-H", ENDPOINT))

# ── …and a real remote podman actually accepts it ────────────────────
svc = subprocess.Popen(
    ["podman", "system", "service", "--time=0", ENDPOINT],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    # Give the service a moment to bind before the first call.
    deadline = time.time() + 20
    ok = False
    while time.time() < deadline:
        probe = rb.version(fmt="{{.Server.Version}}", timeout=10)
        if probe.returncode == 0 and probe.stdout.strip():
            ok = True
            break
        time.sleep(1)
    checks["remote podman answers over the emitted flag"] = ok
    checks["remote ps succeeds"] = rb.ps(fmt="{{.Names}}", timeout=20).returncode == 0
    # A read that goes through the same generic run() path the update core
    # uses, so this isn't only exercising the typed helpers.
    gen = rb.run(["info", "--format", "{{.Host.OS}}"], timeout=20)
    checks["generic run() reaches the remote too"] = (
        gen.returncode == 0 and gen.stdout.strip() != "")

    # ── …and so does a STORED connection, by name ────────────────
    # `context://nas` → `podman --connection nas`. Docksentry grew this
    # spelling because of what `--url` does on Podman, measured on 4.9.3
    # against a local sshd:
    #
    #   * `podman --url ssh://…` ignores `~/.ssh/config` (docker, which
    #     shells out to the real ssh binary, honours it), and
    #   * it borrows the identity of whichever stored connection is the
    #     DEFAULT one. With two connections on the same URI — the default
    #     holding an unauthorised key, a second holding the right one —
    #     `--url` failed with "ssh: unable to authenticate" while
    #     `--connection <the second>` listed containers.
    #
    # So on a machine with more than one connection, a URL endpoint
    # cannot be pointed at the right key at all. What this check proves
    # is the narrow, self-contained half: a real podman accepts the flag
    # we emit and answers on the connection we name. The key half needs
    # an sshd and key material and stays a manual procedure.
    CONN = lf.name("ds-selftest-conn")
    podman = shutil.which("podman")
    subprocess.run([podman, "system", "connection", "remove", CONN],
                   capture_output=True)
    added = subprocess.run(
        [podman, "system", "connection", "add", CONN, ENDPOINT],
        capture_output=True, text=True, timeout=30)
    if added.returncode == 0:
        try:
            cb = RemoteBackend(f"context://{CONN}", name="podbox",
                               cli_binary="podman")
            checks["context:// emits --connection <name>"] = (
                cb.global_args == ("--connection", CONN))
            named = cb.version(fmt="{{.Server.Version}}", timeout=20)
            checks["a real podman answers on the named connection"] = (
                named.returncode == 0 and named.stdout.strip() != "")
            # A name podman has never heard of must fail loudly rather
            # than quietly falling back to the local socket — otherwise a
            # typo'd DOCKER_HOSTS entry would report the WRONG machine's
            # containers under the remote host's name.
            miss = RemoteBackend(f"context://{lf.name('ds-selftest-nope')}",
                                 cli_binary="podman").ps(timeout=20)
            checks["an unknown connection name fails, it does not fall back"] = (
                miss.returncode != 0)
        finally:
            subprocess.run([podman, "system", "connection", "remove", CONN],
                           capture_output=True)
    else:
        print("  (skipping the named connection: `connection add` refused)")
finally:
    svc.terminate()
    try:
        svc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        svc.kill()



def _kernel_cgroup_version():
    """"2" or "1" from the filesystem type at /sys/fs/cgroup, None if unread.

    `cgroup2` there is the unified hierarchy; `tmpfs` is the v1 (or
    hybrid) layout, which podman reports as v1. The podman under test is
    local, so its kernel is this one. Here, 18.11.2026: `stat -f -c %T
    /sys/fs/cgroup` says cgroup2fs and podman says v2."""
    try:
        with open("/proc/self/mounts", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3 and parts[1] == "/sys/fs/cgroup":
                    return {"cgroup2": "2", "tmpfs": "1"}.get(parts[2])
    except OSError:
        pass
    return None


# ── a real recreate, in a real pod ───────────────────────────────────
# The shapes are pinned in test_podman_recreate.py without needing a
# runtime; this is the half that only a real Podman can answer. A pod,
# because a pod member exercises all three differences at once.
POD, CTR = lf.name("ds-selftest-pod"), lf.name("ds-selftest-ctr")
_have_image = pb.run(["image", "exists", "alpine:3.19"], timeout=30).returncode == 0
if not _have_image:
    _have_image = pb.run(["pull", "-q", "alpine:3.19"], timeout=300).returncode == 0

if _have_image:
    import json as _json
    from update_checker import UpdateChecker   # noqa: E402
    lf.arm("podman")
    pb.run(["rm", "-f", "-v", CTR], timeout=30)
    pb.run(["pod", "rm", "-f", POD], timeout=30)
    try:
        made = pb.run(lf.stamp(["pod", "create", "--name", POD]),
                      timeout=60).returncode == 0
        made = made and pb.run(
            lf.stamp(["run", "-d", "--pod", POD, "--name", CTR,
                      "alpine:3.19", "sleep", "600"]),
            timeout=120).returncode == 0
        checks["a pod and a member can be created"] = made
        if made:
            uc = UpdateChecker.__new__(UpdateChecker)
            uc._backend = pb
            # The rollback path below reads `self.config`, and a bare
            # `__new__` has none — so the moment the rebuilt run failed,
            # the recovery meant to handle that died with an
            # AttributeError and took the procedure with it (hosted
            # runner, 16.11.2026).
            uc.config = types.SimpleNamespace(docker_stop_timeout=60,
                                              debug=False)
            raw = pb.run(["inspect", CTR], timeout=30).stdout
            cfg = _json.loads(raw)[0]
            pod_id = cfg.get("Pod") or ""
            # The pod carries this run's label, as the member does: its
            # infra container is a container this procedure makes too,
            # and without the label nothing removed pod and infra after
            # a run that was killed.
            checks["the pod carries the label of this run"] = bool(
                pod_id) and any(pod_id.startswith(x) for x in
                                lf.pods("podman", os.getpid()))
            # Thread the daemon's real cgroup version through, which is
            # what the production recreate paths do. Passing None means
            # "could not detect — emit as for v1", and on a cgroup-v2
            # host that emits `--memory-swappiness`, which crun rejects
            # outright (#50, fixed in the code, re-introduced here by
            # the caller). Both machines are cgroup v2 and podman reports
            # MemorySwappiness: 0 on both. Why the flag went through
            # here and not on the runner: measured 18.11.2026 with
            # `podman info --format '{{.Host.OCIRuntime.Name}}'`, the
            # podman 4.9.3 here runs runc 1.3.5 and crun is not
            # installed. The runner's runtime was not measured; that it
            # is crun is a reading of its error message ("crun: …").
            # An earlier version of this comment said "the crun here
            # tolerated the flag", which was a guess.
            _cgv = UpdateChecker._cgroup_version(pb)
            cmd = uc._build_run_args(cfg, "alpine:3.19", CTR, None,
                                     cgroup_version=_cgv)
            # The host's cgroup version is read independently of the
            # probe under test: from the kernel, as the filesystem type
            # mounted at /sys/fs/cgroup. The check used to ask the
            # probe's own answer (`_cgv != "2" or …`), and the bug it is
            # named after made the probe say "1" on every podman host —
            # which made the check true. Measured 18.11.2026: with the
            # probe put back to the docker field only, it stayed green.
            _host_cgv = _kernel_cgroup_version()
            checks["the cgroup version can be read from the kernel here"] = (
                _host_cgv is not None)
            checks["the probe reads the cgroup version the kernel mounts"] = (
                _cgv == _host_cgv)
            if _cgv != _host_cgv:
                print(f"      → probe said {_cgv!r}, the kernel mounts "
                      f"cgroup v{_host_cgv}")
            checks["the rebuilt command respects the host's cgroup version"] = (
                _host_cgv is not None
                and (_host_cgv != "2" or "--memory-swappiness" not in cmd))

            checks["the rebuilt command is argv, all strings"] = all(
                isinstance(a, str) for a in cmd)
            checks["it rejoins the pod rather than the infra namespace"] = (
                "--pod" in cmd and f"container:{pod_id}" not in cmd)

            # The sequence a real update performs: stop, rename aside, run.
            pb.run(["rm", "-f", "-v", CTR + "_old"], timeout=30)
            pb.run(["stop", "-t", "3", CTR], timeout=60)
            pb.rename(CTR, CTR + "_old", timeout=30)
            run = pb.run(cmd[1:], timeout=120)
            checks["podman accepts the rebuilt run command"] = (
                run.returncode == 0)
            if run.returncode != 0:
                print("    podman said: " + (run.stderr or "").strip()[:180])
                uc._rollback_to_old(CTR, CTR + "_old")
            else:
                after = pb.run(["inspect", CTR, "--format", "{{.Pod}}"],
                               timeout=30).stdout.strip()
                checks["and the container is still in its pod afterwards"] = (
                    after == pod_id)
    finally:
        pb.run(["rm", "-f", "-v", CTR, CTR + "_old"], timeout=30)
        pb.run(["pod", "rm", "-f", POD], timeout=60)

    # ── a run that is killed with -9 ─────────────────────────────────
    # It cannot clean up after itself. A child makes a pod and a member
    # the way this file does and is killed; what it left is there, and
    # the sweep every later run begins with removes it: the member, the
    # pod and the pod's infra container.
    _KILLED = (
        "import subprocess, sys, time\n"
        "sys.path.insert(0, %r)\n"
        "import livefixture as lf\n"
        "lf.arm('podman')\n"
        "pod, ctr = lf.name('ds-selftest-kpod'), lf.name('ds-selftest-kctr')\n"
        "r = subprocess.run(['podman'] + lf.stamp(\n"
        "    ['pod', 'create', '--name', pod]), capture_output=True)\n"
        "ok = r.returncode == 0\n"
        "r = subprocess.run(['podman'] + lf.stamp(\n"
        "    ['run', '-d', '--pod', pod, '--name', ctr, '--stop-signal',\n"
        "     'SIGKILL', 'alpine:3.19', 'sleep', '600']), capture_output=True)\n"
        "ok = ok and r.returncode == 0\n"
        "print('ready' if ok else 'failed', pod, ctr, flush=True)\n"
        "time.sleep(120)\n")
    _kp = subprocess.Popen(
        [sys.executable, "-c",
         _KILLED % os.path.dirname(os.path.abspath(__file__))],
        stdout=subprocess.PIPE, text=True)
    _kpod = _kctr = ""
    try:
        _words = _kp.stdout.readline().split()
        _kp.kill()
        _kp.wait()
        if len(_words) == 3:
            _kpod, _kctr = _words[1], _words[2]
        if _words[:1] == ["ready"]:
            def _exists(kind, ref):
                return pb.run([kind, "exists", ref], timeout=30).returncode == 0
            checks["a run killed with -9 leaves its pod and its member "
                   "behind"] = (_exists("pod", _kpod)
                                and _exists("container", _kctr))
            lf.sweep("podman")
            checks["…and the next run's sweep removes both, the pod's "
                   "infra container with it"] = (
                not _exists("pod", _kpod)
                and not _exists("container", _kctr))
        else:
            print("  (skipping the killed run: the child could not make "
                  "its pod)")
    finally:
        if _kp.poll() is None:
            _kp.kill()
            _kp.wait()
        if _kctr:
            pb.run(["rm", "-f", "-v", _kctr], timeout=30)
        if _kpod:
            pb.run(["pod", "rm", "-f", _kpod], timeout=60)
else:
    print("  (skipping the recreate: alpine:3.19 unavailable)")


def main():
    ok = True
    for desc, passed in checks.items():
        print(f"  {'✅' if passed else '❌'} {desc}")
        ok = ok and passed
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
