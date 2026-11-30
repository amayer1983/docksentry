#!/usr/bin/env python3
"""The self-update helper's log path stays one file name.

The helper container runs the swap as `sh -c "(<script>) > <log> 2>&1"`,
and `<log>` is built from DATA_DIR, which the deployment sets. Driven
with a real `sh` on DATA_DIRs whose names have a space and a `;` in
them: the script's output has to land in that directory's
selfupdate_helper.log, and nothing after the `;` may run.

Exits non-zero on any failure.
"""
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import selfupdate                                            # noqa: E402

checks = {}


def check(label, ok, why=""):
    checks[label] = bool(ok)
    if not ok and why:
        print(f"      → {label}: {why}")


build = getattr(selfupdate, "logged_script", None)
root = tempfile.mkdtemp()
sh = shutil.which("sh")
LABELS = ("a DATA_DIR with a space: the swap's output lands in its "
          "selfupdate_helper.log",
          "a DATA_DIR with a `;`: the output lands in its log",
          "…and nothing in DATA_DIR's name runs as a command",
          "an ordinary DATA_DIR gets the same log, stderr included")


def run(script):
    """`sh -c script` in `root`, so a stray `touch ran` would land there."""
    return subprocess.run([sh, "-c", script], capture_output=True, text=True,
                          timeout=10, cwd=root)


def log_of(d):
    p = os.path.join(d, "selfupdate_helper.log")
    return open(p).read() if os.path.exists(p) else None


if build is None or sh is None:
    for label in LABELS:
        check(label, False, f"logged_script {build!r}, sh {sh!r}")
else:
    spaced = os.path.join(root, "my data")
    os.makedirs(spaced)
    res = run(build("echo swapped", spaced))
    got = log_of(spaced)
    check(LABELS[0], res.returncode == 0 and got == "swapped\n",
          f"rc {res.returncode}, stderr {res.stderr!r}, log {got!r}")

    semi = os.path.join(root, "d;touch ran;x")
    os.makedirs(semi)
    res = run(build("echo swapped", semi))
    got = log_of(semi)
    check(LABELS[1], res.returncode == 0 and got == "swapped\n",
          f"rc {res.returncode}, stderr {res.stderr!r}, log {got!r}")
    check(LABELS[2], not os.path.exists(os.path.join(root, "ran")),
          f"ran exists: {sorted(os.listdir(root))!r}")

    plain = os.path.join(root, "data")
    os.makedirs(plain)
    res = run(build("echo swapped; echo again >&2", plain))
    got = log_of(plain)
    check(LABELS[3], res.returncode == 0 and got == "swapped\nagain\n"
          and res.stdout == res.stderr == "", f"log {got!r}, {res!r}")

# ── the swap itself hands the helper that script ─────────────────────
# `swap` with the docker calls stood in: what reaches the helper's
# `sh -c` is run with a real sh, with the swap script replaced by an
# echo. Its output has to land in the log of a DATA_DIR with a space.
import types                                                 # noqa: E402
import update_checker                                        # noqa: E402

LABEL = "the swap hands the helper the quoted log path"
spaced2 = os.path.join(root, "swap data")
os.makedirs(spaced2)
launched = []


def fake_run(argv, **k):
    if argv[:3] == ["docker", "run", "-d"]:
        launched.append(argv)
        return types.SimpleNamespace(returncode=1, stdout="",
                                     stderr="stood in")
    return types.SimpleNamespace(returncode=0, stdout="[]", stderr="")


saved = {n: getattr(selfupdate, n) for n in (
    "subprocess", "write_marker", "build_script", "host_docker_socket",
    "host_mount_source", "_being_stopped", "_not_happened")}
saved_uc = {n: getattr(update_checker.UpdateChecker, n) for n in (
    "_image_config", "_build_run_args", "_cgroup_version")}
try:
    selfupdate.subprocess = types.SimpleNamespace(
        run=fake_run, TimeoutExpired=subprocess.TimeoutExpired,
        SubprocessError=subprocess.SubprocessError)
    selfupdate.write_marker = lambda *a, **k: None
    selfupdate.build_script = lambda *a, **k: "echo swapped"
    selfupdate.host_docker_socket = lambda c: "/var/run/docker.sock"
    selfupdate.host_mount_source = lambda c, dest: "/host" + dest
    selfupdate._being_stopped = lambda: False
    selfupdate._not_happened = lambda *a, **k: None
    update_checker.UpdateChecker._image_config = staticmethod(
        lambda image: {})
    update_checker.UpdateChecker._build_run_args = staticmethod(
        lambda cfg, image, name, *a, **k: ["docker", "run", "-d", "--name",
                                           name, image])
    update_checker.UpdateChecker._cgroup_version = staticmethod(lambda: 2)
    ctx = types.SimpleNamespace(
        config=types.SimpleNamespace(data_dir=spaced2,
                                     docker_stop_timeout=60),
        t=lambda key, **k: key, send_message=lambda *a, **k: None)
    selfupdate.swap(ctx, {"Image": "sha256:old"}, "docksentry",
                    "amayer1983/docksentry:latest")
finally:
    for n, v in saved.items():
        setattr(selfupdate, n, v)
    for n, v in saved_uc.items():
        setattr(update_checker.UpdateChecker, n, v)
if not launched or sh is None:
    check(LABEL, False, f"launched {launched!r}, sh {sh!r}")
else:
    res = run(launched[0][-1])
    got = log_of(spaced2)
    check(LABEL, res.returncode == 0 and got == "swapped\n"
          and launched[0][-4:-1] == ["docker:cli", "sh", "-c"],
          f"script {launched[0][-1]!r}, rc {res.returncode}, log {got!r}")

shutil.rmtree(root, ignore_errors=True)
failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
sys.exit(1 if failed else 0)
