#!/usr/bin/env python3
"""A self-update keeps the old version until the new one stays up (F8).

`docker run -d` answers as soon as the container exists. The helper
script removed `<name>_old` right then, so a new version that died a
few seconds later left Docksentry dead with nothing to go back to
(OPS-13). Measured on ad61870 with the real helper in a docker:cli
container against Docker 29.5 and Podman 4.9: an image that exits after
3 s, the same under `--restart unless-stopped`, and a healthy one — in
all three `<name>_old` was gone within five seconds.

What runs here is the script `_prepare_helper` builds — the one `swap`
hands to the helper, wrapped the way `logged_script` wraps it — under
`sh`, against a stand-in `docker` on PATH and a `sleep` that moves a
clock instead of waiting. The stand-in answers `inspect -f` by
evaluating the real Go template the script sends, in Docker's shape
(`.State.Health` absent without a healthcheck) and in Podman's (present
with an empty status — measured through docker:cli on 01.12.2026).

Then the start of the version that was rolled back to: the note the
helper left, read the way the exit marker is read, the words on the
channels, and the history row. `main.py`'s boot is read as a tree for
the wiring, as `test_selfupdate_chain.py` does for the recreate report.
"""
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import selfupdate  # noqa: E402
from i18n import get_translator  # noqa: E402
from update_checker import UpdateChecker as _UC  # noqa: E402

checks = {}

#: The id of the image the helper starts, and of a later one.
NEW_ID = "sha256:" + "ab" * 32
NEWER_ID = "sha256:" + "cd" * 32

#: The shipped image's healthcheck (Dockerfile: 60 s, 10 s, 3 retries).
OUR_HC = {"Test": ["CMD-SHELL", "python3 /app/healthcheck.py || exit 1"],
          "Interval": 60 * 10**9, "Timeout": 10 * 10**9, "Retries": 3}

FAKE_DOCKER = r'''#!PY
"""docker, stood in: containers in a JSON file, time from the fake sleep."""
import json, os, re, sys

ST = os.environ["FAKE_STATE"]
st = json.load(open(ST))
now = sum(float(x) for x in open(os.environ["FAKE_CLOCK"]).read().split())
argv = sys.argv[1:]
st["calls"].append([now, argv])


def save():
    json.dump(st, open(ST, "w"))


def killed():
    """The helper is killed here (SIGKILL: a reboot, the OOM killer).
    What this call printed is written out first, as the real CLI's line
    is in the log by the time it returns. I stay until the driver has
    read what is left and removed its directory: what the log holds at
    that read is what was written before the kill, however loaded the
    machine is."""
    save()
    import signal, time
    sys.stdout.flush()
    sys.stderr.flush()
    os.kill(os.getppid(), signal.SIGKILL)
    for _ in range(1000):
        if not os.path.exists(ST):
            break
        time.sleep(0.01)
    sys.exit(137)


# `kill_at`: [verb, n, "before" or "after"]: the helper dies at the n-th
# call of that verb (from 1), before the daemon did it or right after.
_ka = st.get("kill_at") or None
_kill_after = False
if _ka and argv[:1] == [_ka[0]] and sum(
        1 for _, a in st["calls"] if a[:1] == [_ka[0]]) == _ka[1]:
    if _ka[2] == "before":
        st["killed_before"] = argv
        killed()
    _kill_after = True


EXT = {"ext1": ([9], [], False), "ext2": ([9, 21], [], False),
       "gap": ([9], [(7, 9)], False), "ext1_hc": ([9], [], True),
       "gap_hc": ([9], [(7, 9)], True), "ext_slow": ([100], [], False)}


def view(c):
    """What inspect sees of container `c` at `now`."""
    p, t0 = c["profile"], c["t0"]
    running, restarts, started, health = True, 0, t0, None
    if p == "crash":
        running = now < t0 + 3
    elif p == "loop":
        restarts = int((now - t0) // 3)
        started = t0 + 3 * restarts
    elif p == "hc_healthy":
        health = "healthy" if now >= t0 + 4 else "starting"
    elif p == "hc_unhealthy":
        health = "unhealthy" if now >= t0 + 6 else "starting"
    elif p == "hc_starting":
        health = "starting"
    elif p == "unh_die20":
        # A compose-overridden short check that says unhealthy at 6 s and
        # a version that dies at 20 s, inside the half minute.
        running = now < t0 + 20
        health = "unhealthy" if now >= t0 + 6 else "starting"
    elif p == "die45":
        # C9: runs on through the half minute and dies at 45 s, its
        # healthcheck still `starting` until then.
        running = now < t0 + 45
        health = "starting"
    elif p in ("old_healthy", "old_unhealthy", "old_starting"):
        health = p[4:]
    elif p == "rise":
        # A death: the count moves, the StartedAt of the first start stays
        # in the stand-in's answer (the helper must not need both).
        restarts = 1 if now >= t0 + 9 else 0
    elif p in EXT:
        # Somebody's `docker restart` (or the like) in the watch: a new
        # StartedAt, the count stays 0 (measured on Docker 29.10.2 and
        # Podman 4.9.4); the gap is the look between stop and start.
        times, gaps, hc = EXT[p]
        started = max([t0] + [t0 + x for x in times if now >= t0 + x])
        running = not any(t0 + a <= now < t0 + b for a, b in gaps)
        if hc:
            health = "healthy" if now >= started + 12 else "starting"
        elif p == "ext_slow":
            health = "starting"
    if c.get("stopped"):
        running = False
    if health is None:
        hobj = {"Status": ""} if st["shape"] == "podman" else None
    else:
        hobj = {"Status": health}
    return {"State": {"Running": running, "StartedAt":
                      "2026-12-01T00:%09.3fZ" % started, "Health": hobj},
            "RestartCount": restarts}


def field(obj, path):
    for k in path.strip(".").split("."):
        obj = obj.get(k) if isinstance(obj, dict) else None
    return obj


def truth(v):
    # Go: a non-nil pointer to a struct is true, whatever it holds.
    return isinstance(v, dict) or bool(v)


def render(fmt, obj):
    out, stack = [], []          # stack: (parent active, condition)

    def active():
        return not stack or (stack[-1][0] and stack[-1][1])

    for tok in re.split(r"(\{\{.*?\}\})", fmt):
        if not (tok.startswith("{{") and tok.endswith("}}")):
            if active():
                out.append(tok)
            continue
        expr = tok[2:-2].strip()
        if expr.startswith("if "):
            stack.append((active(), truth(field(obj, expr[3:]))))
        elif expr == "else":
            parent, cond = stack.pop()
            stack.append((parent, not cond))
        elif expr == "end":
            stack.pop()
        elif active():
            v = field(obj, expr)
            out.append("true" if v is True else "false" if v is False
                       else "<no value>" if v is None else str(v))
    return "".join(out)


def boot(when):
    """The new Docksentry gets as far as its start's helper-log block
    while the helper still watches it — the usual case for an
    `unhealthy` verdict, which takes minutes for our image."""
    if st.get("boot") != when or st.get("booted"):
        return
    st["booted"] = True
    lp = os.path.join(os.path.dirname(st["note_path"]),
                      "selfupdate_helper.log")
    sys.path.insert(0, os.environ["FAKE_APP"])
    import selfupdate
    take = getattr(selfupdate, "take_helper_log", None)
    if take:
        st["boot_took"] = take(lp)
    elif os.path.exists(lp):
        # What main.py did until the F8 review: read it and remove it.
        st["boot_took"] = open(lp).read()
        os.unlink(lp)


cs = st["containers"]
# `old_up`: [up, down]: the daemon starts the stopped `ds_old` that many
# seconds after the new container's start (a daemon restart under
# `live-restore` does, on the `always` the helper lent it: measured on
# Docker 29.10.2, 21.12.2026), and `ds_old` is stopped again at `down`
# (its own start has the daemon stop it; None: not yet).
_ou = st.get("old_up")
if (_ou and "ds_old" in cs and cs.get("ds", {}).get("gen") == "new"
        and not cs["ds"].get("never_started")):
    _t = now - cs["ds"]["t0"]
    if _t >= _ou[0] and not st.get("old_upped"):
        cs["ds_old"]["stopped"] = False
        st["old_upped"] = True
    if _ou[1] is not None and _t >= _ou[1] and not st.get("old_downed"):
        cs["ds_old"]["stopped"] = True
        st["old_downed"] = True
cmd = argv[0] if argv else ""
rc = 0
if cmd == "rm":
    force = "-f" in argv
    n = argv[-1]
    if (st.get("refuse", {}).get("rm_old") and n.endswith("_old")
            and not force):
        # The remove of `<n>_old` after a kept watch, refused.
        print(st["refuse"]["rm_old"], file=sys.stderr)
        rc = 1
    elif n in cs and (force or not view(cs[n])["State"]["Running"]):
        del cs[n]
    elif not force:
        if n in cs:
            # Docker's words for a running container without -f
            # (measured 03.12.2026, Docker 29.5.3, rc 1).
            print("Error response from daemon: cannot remove container \""
                  + n + "\": container is running: stop the container "
                  "before removing or force remove", file=sys.stderr)
        rc = 1
elif cmd == "stop":
    if st.get("refuse", {}).get("stop"):
        print(st["refuse"]["stop"], file=sys.stderr)
        rc = 1
    elif argv[-1] in cs:
        cs[argv[-1]]["stopped"] = True
    else:
        rc = 1
elif cmd == "rename":
    a, b = argv[1], argv[2]
    if st.get("refuse", {}).get("rename") and b.endswith("_old"):
        print(st["refuse"]["rename"], file=sys.stderr)
        rc = 1
    elif a in cs and b not in cs:
        cs[b] = cs.pop(a)
    else:
        rc = 1
elif cmd == "run":
    n = argv[argv.index("--name") + 1]
    if n in cs:
        rc = 125
    else:
        cs[n] = {"gen": "new", "t0": now, "profile": st["profile"]}
        print(st.get("run_id") or "newid")
elif cmd == "create":
    # The new container exists, not started: what `docker create` leaves
    # (measured on Docker 29.10.2 and Podman 4.9.4). It prints its id.
    n = argv[argv.index("--name") + 1]
    if st.get("refuse", {}).get("create"):
        print(st["refuse"]["create"], file=sys.stderr)
        rc = 125
    elif n in cs:
        print("Conflict. The container name is already in use",
              file=sys.stderr)
        rc = 125
    else:
        cs[n] = {"gen": "new", "t0": now, "profile": st["profile"],
                 "stopped": True, "networks": [], "never_started": True,
                 "id": st.get("run_id") or "newid",
                 "policy": (argv[argv.index("--restart") + 1]
                            if "--restart" in argv else "")}
        print(st.get("run_id") or "newid")
elif cmd == "network" and argv[1:2] == ["connect"]:
    net, n = argv[-2], argv[-1]
    why = st.get("refuse", {}).get("connect:" + net)
    if why:
        print(why, file=sys.stderr)
        rc = 1
    elif n not in cs:
        print("Error: No such container: " + n, file=sys.stderr)
        rc = 1
    else:
        cs[n].setdefault("networks", []).append(net)
elif cmd == "start":
    old_gen = argv[-1] in cs and cs[argv[-1]]["gen"] == "old"
    if old_gen:
        st["note_at_start"].append(os.path.exists(st["note_path"]))
    if st.get("refuse", {}).get("start") and not old_gen:
        print(st["refuse"]["start"], file=sys.stderr)
        rc = 1
    elif st.get("refuse", {}).get("start_old") and (
            old_gen or st.get("refuse", {}).get("start_old") == "all"):
        # The old container's own start refused (the way back that does
        # not work): it stays stopped.
        print("Error response from daemon: cannot start", file=sys.stderr)
        rc = 1
    elif argv[-1] in cs:
        if st.get("kill_at_start") and not old_gen:
            # The helper is killed (reboot, daemon restart) after the
            # create and before the start.
            save()
            import signal
            os.kill(os.getppid(), signal.SIGKILL)
            sys.exit(137)
        cs[argv[-1]]["stopped"] = False
        cs[argv[-1]]["never_started"] = False
        cs[argv[-1]]["t0"] = now
        if not old_gen:
            print(argv[-1])
    else:
        rc = 1
elif cmd == "inspect":
    n = argv[-1]
    if n in cs and cs[n]["gen"] == "new":
        boot("inspect")
    typed = argv[argv.index("--type") + 1] if "--type" in argv else ""
    if not typed and n in st.get("images", []) and n not in cs:
        # An image (or a volume) of that name answers a question that
        # was not asked about a container: Docker's `inspect` without
        # --type looks at objects of every kind. The container's
        # fields are not there (a template error, exit 1), the id is.
        fmt = argv[argv.index("-f") + 1] if "-f" in argv else ""
        if "State" in fmt or "RestartCount" in fmt:
            print("template: can't evaluate field State in type "
                  "image.InspectResponse", file=sys.stderr)
            save()
            sys.exit(1)
        print("sha256:" + "ee" * 32)
        save()
        sys.exit(0)
    new = n in cs and cs[n]["gen"] == "new"
    p = st["profile"]
    if new and p == "vanish" and now >= cs[n]["t0"] + 5:
        # Answered its first looks, then removed (by a person, another
        # tool): from here on the daemon says it is not there.
        del cs[n]
        new = False
    # The daemon that does not answer about the new one: always (deaf),
    # after its first looks (mute), or once in the middle (blip).
    silent = new and (p == "deaf"
                      or (p == "mute" and now >= cs[n]["t0"] + 5)
                      or (p == "blip" and cs[n]["t0"] + 10 <= now
                          < cs[n]["t0"] + 12))
    if silent:
        print("Cannot connect to the Docker daemon at "
              "unix:///var/run/docker.sock. Is the docker daemon running?",
              file=sys.stderr)
        rc = 1
    elif n not in cs:
        print(("Error: No such container: " if typed == "container"
               else "Error: No such object: ") + n, file=sys.stderr)
        rc = 1
    else:
        print(render(argv[argv.index("-f") + 1], view(cs[n])))
elif cmd == "logs":
    boot("logs")
    print("last words of " + argv[-1])
elif cmd == "update":
    # `update --restart=<policy> <id or name>` (C7). Podman 4.9 has no
    # `update --restart` (refuse["update"]).
    pol = next((a.split("=", 1)[1] for a in argv
                if a.startswith("--restart=")), None)
    ref = argv[-1]
    n = next((k for k, c in cs.items() if ref in (k, c.get("id"))), None)
    if st.get("refuse", {}).get("update"):
        print(st["refuse"]["update"], file=sys.stderr)
        rc = 125
    elif n is None:
        print("Error: No such container: " + ref, file=sys.stderr)
        rc = 1
    else:
        cs[n]["policy"] = pol
        print(ref)
save()
if _kill_after:
    killed()
sys.exit(rc)
'''

FAKE_SLEEP = '#!/bin/sh\necho "$1" >> "$FAKE_CLOCK"\n'


def _script(data_dir, hc=OUR_HC, label="3.0.1", reply_to=None, own_hc=None,
            networks=None, mode=None, policy=None, own_id=None):
    """The helper script as `swap` builds it, taken from the helper's
    `docker run` (the daemon stood in for; that run is refused, so
    `swap` stops there), wrapped by `logged_script` as `swap` wraps it
    when the data directory is mounted."""
    image_cfg = {"Entrypoint": ["python3", "/app/main.py"], "Cmd": None,
                 "Labels": {"org.opencontainers.image.version": label},
                 "Healthcheck": hc}
    inspect = {"Name": "/ds", "Image": "sha256:old",
               "Id": own_id or ("abc123def456" + "0" * 52),
               "Config": {"Image": "repo/ds:latest", "Env": [],
                          "Labels": {},
                          "Healthcheck": hc if own_hc is None else own_hc,
                          "Entrypoint": ["python3", "/app/main.py"],
                          "Cmd": None},
               "HostConfig": {"NetworkMode": mode} if mode else {},
               "Mounts": []}
    if policy is not None:
        inspect["HostConfig"]["RestartPolicy"] = {"Name": policy,
                                                  "MaximumRetryCount": 0}
    if networks is not None:
        inspect["NetworkSettings"] = {"Networks": networks}
    ctx = types.SimpleNamespace(
        config=types.SimpleNamespace(
            docker_stop_timeout=60, data_dir=data_dir,
            selfupdate_marker_file=os.path.join(data_dir, "marker.json"),
            selfupdate_rollback_file=os.path.join(
                data_dir, "selfupdate_rolled_back.json")),
        t=lambda k, **kw: k, tell=lambda *a, **k: None,
        send_message=lambda *a, **k: None)
    helper = []

    def _run(args, **kw):
        a = list(args)
        if a[:3] == ["docker", "image", "inspect"]:
            return types.SimpleNamespace(
                returncode=0, stdout=json.dumps([{"Id": NEW_ID,
                                                  "Config": image_cfg}]),
                stderr="")
        if a[:3] == ["docker", "run", "-d"] and "docker:cli" in a:
            helper.append(a)
            return types.SimpleNamespace(returncode=1, stdout="",
                                         stderr="refused here")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    real_run = selfupdate.subprocess.run
    real_img = _UC.__dict__["_image_config"]
    real_cg = _UC.__dict__["_cgroup_version"]
    selfupdate.subprocess.run = _run
    _UC._image_config = staticmethod(lambda ref: dict(image_cfg))
    _UC._cgroup_version = classmethod(lambda cls, backend=None: "2")
    try:
        selfupdate.swap(ctx, inspect, "ds", "repo/ds:latest",
                        reply_to=reply_to)
    finally:
        selfupdate.subprocess.run = real_run
        _UC._image_config = real_img
        _UC._cgroup_version = real_cg
    script = helper[0][-1] if helper else "exit 99"
    return selfupdate.logged_script(script, data_dir)


def drive(profile, old="old_none", shape="docker", hc=OUR_HC, boot=None,
          reply_to=None, run_id=None, images=(), networks=None, mode=None,
          refuse=None, kill_at_start=False, policy=None, own_id=None,
          kill_at=None, old_up=None):
    """Run the helper script once. What is left afterwards. `boot`:
    when the new version reaches its start's helper-log block — at the
    helper's first look at it (`inspect`), or between the verdict and
    the rollback (`logs`)."""
    tmp = tempfile.mkdtemp(prefix="f8alive-")
    try:
        data = os.path.join(tmp, "data")
        fbin = os.path.join(tmp, "bin")
        os.makedirs(data)
        os.makedirs(fbin)
        with open(os.path.join(fbin, "docker"), "w") as f:
            f.write(FAKE_DOCKER.replace("#!PY", "#!" + sys.executable, 1))
        with open(os.path.join(fbin, "sleep"), "w") as f:
            f.write(FAKE_SLEEP)
        for n in ("docker", "sleep"):
            os.chmod(os.path.join(fbin, n), 0o755)
        state = os.path.join(tmp, "state.json")
        clock = os.path.join(tmp, "clock")
        open(clock, "w").close()
        note = os.path.join(data, "selfupdate_rolled_back.json")
        json.dump({"containers": {"ds": {"gen": "old", "t0": -100,
                                         "profile": old,
                                         "id": own_id or (
                                             "abc123def456" + "0" * 52),
                                         "policy": policy or ""}},
                   "kill_at": kill_at, "old_up": old_up,
                   "profile": profile, "shape": shape, "calls": [],
                   "note_path": note, "note_at_start": [],
                   "boot": boot, "run_id": run_id, "images": list(images),
                   "refuse": refuse or {}, "kill_at_start": kill_at_start},
                  open(state, "w"))
        script = _script(data, hc=hc, reply_to=reply_to, networks=networks,
                         mode=mode, policy=policy, own_id=own_id)
        env = dict(os.environ, FAKE_STATE=state, FAKE_CLOCK=clock,
                   FAKE_APP=os.path.dirname(selfupdate.__file__),
                   PATH=fbin + os.pathsep + os.environ.get("PATH", ""))
        r = subprocess.run(["sh", "-c", script], env=env, timeout=300,
                           capture_output=True, text=True)
        st = json.load(open(state))
        log = os.path.join(data, "selfupdate_helper.log")
        run_at = next((t for t, a in st["calls"]
                       if a[:1] in (["run"], ["create"])), None)
        rm_old = [t for t, a in st["calls"] if a == ["rm", "ds_old"]]
        return types.SimpleNamespace(
            rc=r.returncode,
            gens={n: c["gen"] for n, c in st["containers"].items()},
            stopped={n: bool(c.get("stopped"))
                     for n, c in st["containers"].items()},
            rm_old_after=(rm_old[0] - run_at) if rm_old and run_at is not None
            else None,
            note=(json.load(open(note)) if os.path.exists(note) else None),
            note_at_start=st["note_at_start"],
            calls=[a for _, a in st["calls"]],
            nets={n: c.get("networks") for n, c in st["containers"].items()},
            policies={n: c.get("policy") for n, c in st["containers"].items()},
            ids={n: c.get("id") for n, c in st["containers"].items()},
            never_started={n: bool(c.get("never_started"))
                           for n, c in st["containers"].items()},
            calls_inspect=[x for t, x in st["calls"] if x[:1] == ["inspect"]],
            boot_took=st.get("boot_took"),
            log=open(log, encoding="utf-8").read()
            if os.path.exists(log) else "",
            data=data)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def back(o):
    """Rolled back: the old container under the name, started, no
    `_old`, no new one."""
    return (o.gens == {"ds": "old"} and not o.stopped.get("ds")
            and o.rm_old_after is None)


def kept(o):
    """Updated: the new container under the name, `_old` removed."""
    return o.gens == {"ds": "new"} and o.rm_old_after is not None


# ── a new version that dies, measured on ad61870: `_old` was gone ────
crash = drive("crash")
checks["an image that exits after 3 s is rolled back to the old container"] = (
    back(crash))
checks["…and the helper says it failed (exit 1)"] = crash.rc == 1
checks["…the note names the version that did not come up, and why"] = (
    crash.note is not None
    and {k: crash.note.get(k) for k in ("version", "image", "reason")}
    == {"version": "3.0.1", "image": "repo/ds:latest", "reason": "exited"})
checks["…and the image id, so the automatic self-update can leave it be"] = (
    (crash.note or {}).get("image_id") == NEW_ID)
checks["…a self-update asked for in public carries nobody to answer"] = (
    crash.note is not None and "reply_to" not in crash.note)
checks["…and is there before the old one is started again"] = (
    crash.note_at_start == [True])
checks["…and the helper log has the reason and the new one's last lines"] = (
    "did not stay up (exited)" in crash.log
    and "last words of ds" in crash.log)
checks["…in words the old report of a failed recreate does not match"] = (
    "rolling back" not in crash.log)

loop = drive("loop")
checks["a restart loop (unless-stopped) counts as not up and is rolled back"] = (
    back(loop) and (loop.note or {}).get("reason") == "restarted")

deaf = drive("deaf")
checks["no answer from the daemon about the new one is not up either"] = (
    back(deaf) and (deaf.note or {}).get("reason") == "noanswer")
# F12: the helper's own line for it does not say the new one "did not
# stay up" — not known — and the rollback message quotes that line under
# a headline that says so (delta audit of 3.0: the two contradicted).
checks["F12: the helper's line for noanswer says the daemon did not answer, "
       "not that the new one did not stay up"] = (
    "did not stay up" not in deaf.log
    and "did not answer while the new container was checked (noanswer)"
    in deaf.log)
_na_msg = selfupdate.rollback_message(
    get_translator("en"), {"version": "3.0.1", "reason": "noanswer"},
    "2.21.0", log_text=deaf.log)
_na_bare = selfupdate.rollback_message(
    get_translator("en"), {"version": "3.0.1", "reason": "noanswer"},
    "2.21.0")
checks["F12: …and the rollback message for it, with the helper's log and "
       "without, never says it did not stay up"] = (
    "did not stay up" not in _na_msg and "did not stay up" not in _na_bare
    and "(noanswer)" in _na_bare)
checks["F12, other way: a verdict still quotes \"did not stay up (exited)\""] = (
    "did not stay up (exited)" in selfupdate.rollback_message(
        get_translator("en"), {"version": "3.0.1", "reason": "exited"},
        "2.21.0"))

# ── a look that fails after one that answered (pre-tag audit P14/P33) ──
# A failed inspect kept the look before it. A new container that
# answered its first looks and was then removed, or a daemon that then
# stopped answering, ran out the wait as up: "stayed up", `rm ds_old`,
# and no Docksentry container left (measured on b7cee1c).
gone = drive("vanish")
checks["F9 P14: a new container that answers, then is gone ('No such "
       "object'), is rolled back as gone"] = (
    back(gone) and (gone.note or {}).get("reason") == "gone"
    and "stayed up" not in gone.log)
mute = drive("mute")
checks["F9 P33: a daemon that answers, then stops answering for the rest "
       "of the wait — not up, rolled back as noanswer"] = (
    back(mute) and (mute.note or {}).get("reason") == "noanswer"
    and "stayed up" not in mute.log)
blip = drive("blip")
checks["F9 P14, other way: one look without an answer in the middle, the "
       "next ones up — kept after the alive rule"] = (
    kept(blip) and blip.note is None and blip.rm_old_after is not None
    and blip.rm_old_after >= selfupdate.__dict__.get("ALIVE_SECONDS", 30))

# ── a healthcheck that says no ───────────────────────────────────────
sick = drive("hc_unhealthy", old="old_healthy")
checks["a new container its healthcheck calls unhealthy is rolled back"] = (
    back(sick) and (sick.note or {}).get("reason") == "unhealthy")

# ── the new version gets as far as its start before the verdict ──────
# Our image's healthcheck needs three minutes or more to say unhealthy,
# so the new version is up by then and reaches the start's helper-log
# block while the helper still watches. Until the F8 review that block
# read the log and removed it; the helper went on writing the reason
# and the last lines into the removed file, and the rolled-back start
# found nothing (review probe: '' for unhealthy, exited and restarted).
_t_en = None
try:
    from i18n import get_translator as _gt  # noqa: E402
    _t_en = _gt("en")
except Exception:                                           # noqa: BLE001
    pass
for prof, old, why in (("hc_unhealthy", "old_healthy", "unhealthy"),
                       ("crash", "old_none", "exited"),
                       ("loop", "old_none", "restarted")):
    o = drive(prof, old=old, boot="inspect")
    checks[f"{why}: a new version that boots before the verdict leaves the "
           f"helper log to the rolled-back start"] = (
        back(o) and o.boot_took == ""
        and f"did not stay up ({why})" in o.log
        and "last words of ds" in o.log)
    _m = (selfupdate.rollback_message(_t_en, o.note, "2.21.0", o.log)
          if _t_en and o.note else "")
    checks[f"…{why}: so the channels hear the reason and the last lines"] = (
        f"did not stay up ({why})" in _m and "last words of ds" in _m)
late = drive("hc_unhealthy", old="old_healthy", boot="logs")
checks["…also when it boots between the verdict and the rollback"] = (
    back(late) and late.boot_took == ""
    and "did not stay up (unhealthy)" in late.log
    and "last words of ds" in late.log)

# ── the other direction: a good update stays, as before ──────────────
up = drive("up")
checks["a new version without a healthcheck that stays up is kept"] = (
    kept(up) and up.rc == 0 and up.note is None)
checks[f"…and `_old` goes once it ran {selfupdate.__dict__.get('ALIVE_SECONDS', 30)} s, not before"] = (
    up.rm_old_after is not None
    and up.rm_old_after >= selfupdate.__dict__.get("ALIVE_SECONDS", 30))

well = drive("hc_healthy", old="old_healthy")
checks["a healthcheck saying healthy is waited for, and the update kept"] = (
    kept(well) and well.note is None)
checks["…`_old` removed once it said so, not before"] = (
    well.rm_old_after is not None and 4 <= well.rm_old_after < 30)

# A kept update whose new version booted during the watch: the log
# stays where it is, and the helper writes its word that the new one
# stayed up into it. The next start takes it and says nothing.
well_boot = drive("hc_healthy", old="old_healthy", boot="inspect")
checks["a kept update that booted during the watch leaves the log, "
       "with the helper's word that it stayed up"] = (
    kept(well_boot) and well_boot.boot_took == ""
    and "stayed up" in well_boot.log)

# A check that was already failing on the old version says nothing
# about the new one: then running without a restart decides.
was_sick = drive("hc_unhealthy", old="old_unhealthy")
checks["a check that already failed on the old version does not roll back"] = (
    kept(was_sick) and was_sick.note is None)

# A check that never reaches a verdict does not decide either (a
# runtime that runs no healthchecks would leave it at `starting`; not
# seen, the case is set up here) — the wait is sized from the image's
# own timings: 280 s for ours.
slow = drive("hc_starting", old="old_healthy")
checks["a healthcheck that never decides keeps an update that stays up"] = (
    kept(slow) and slow.note is None)
checks["…after the wait sized from the image's healthcheck (280 s for ours)"] = (
    slow.rm_old_after is not None and 280 <= slow.rm_old_after < 290)

# ── C9: the old container was still `starting` before the stop ────────
# Until then only the half minute counted: a version that died at 45 s
# was kept (and `_old` removed), and a check that was still starting at
# the stop was no reason for anything. Now the helper watches as long as
# for `healthy`, up to the first verdict, so a death or a restart on the
# way there rolls back. `unhealthy` there ends the watch as kept, not as a
# rollback: nobody knows whether the old one would ever have passed its
# check, and a compose file whose check never passes would otherwise lose
# every good version pressed in the first minute, the image refused.
d45 = drive("die45", old="old_starting")
checks["C9: the old one still starting, the new one dies at 45 s: rolled "
       "back"] = back(d45) and (d45.note or {}).get("reason") == "exited"
d45h = drive("die45", old="old_healthy")
checks["C9: …as it was for a healthy old one"] = (
    back(d45h) and (d45h.note or {}).get("reason") == "exited")
d45n = drive("die45", old="old_none")
checks["C9: …and as before the half-minute rule for an old one without a "
       "check: the 45 s death comes after the keep"] = (
    kept(d45n) and d45n.note is None)
d45u = drive("die45", old="old_unhealthy")
checks["C9: h0 unhealthy keeps the 30 s rule: a death at 45 s is after "
       "it"] = kept(d45u) and d45u.note is None
sl = drive("loop", old="old_starting")
checks["C9: the old one still starting, a restart loop is rolled back"] = (
    back(sl) and (sl.note or {}).get("reason") == "restarted")
su = drive("hc_unhealthy", old="old_starting")
checks["C9: the old one still starting, the new one says unhealthy: kept, "
       "no note, nothing refused"] = (
    kept(su) and su.rc == 0 and su.note is None
    and "did not stay up" not in su.log
    and selfupdate.HELPER_KEPT_LINE in su.log)
checks["C9: …not before the half minute is over (a death inside it still "
       "rolls back)"] = (
    su.rm_old_after is not None
    and selfupdate.ALIVE_SECONDS <= su.rm_old_after
    < selfupdate.ALIVE_SECONDS + 10)
sud = drive("unh_die20", old="old_starting")
checks["C9: …unhealthy at 6 s and dead at 20 s: rolled back (exited)"] = (
    back(sud) and (sud.note or {}).get("reason") == "exited")
sud2 = drive("unh_die20", old="old_healthy")
checks["C9: …as for a healthy old one (control)"] = back(sud2)
ss = drive("hc_starting", old="old_starting")
checks["C9: the old one still starting, a check that never passes: kept "
       "after the wait sized from the image (280 s for ours), no note"] = (
    kept(ss) and ss.note is None and ss.rm_old_after is not None
    and 280 <= ss.rm_old_after < 290)
sh = drive("hc_healthy", old="old_starting")
checks["C9: the old one still starting, the new one says healthy: kept at "
       "once"] = (
    kept(sh) and sh.note is None and sh.rm_old_after is not None
    and 4 <= sh.rm_old_after < 30)
hu = drive("hc_unhealthy", old="old_healthy")
checks["C9, as before: the old one healthy, the new one unhealthy: rolled "
       "back"] = back(hu) and (hu.note or {}).get("reason") == "unhealthy"
ns = drive("up", old="old_starting")
checks["C9: the old one still starting, a new one without a check is kept "
       "by the half-minute rule"] = (
    kept(ns) and ns.rm_old_after is not None and ns.rm_old_after >= selfupdate.ALIVE_SECONDS)

# Podman hands over `.State.Health` with an empty status when there is
# no healthcheck. That has to read as none, not as a verdict pending.
for shape in ("docker", "podman"):
    o = drive("up", old="old_healthy", shape=shape)
    checks[f"{shape}: no healthcheck on the new one reads as none — kept after "
           f"{selfupdate.__dict__.get('ALIVE_SECONDS', 30)} s"] = (
        kept(o) and o.rm_old_after is not None
        and selfupdate.__dict__.get("ALIVE_SECONDS", 30) <= o.rm_old_after < 60)

# ── somebody's `docker restart` in the watch (3.0.0-beta.3, C3) ───────
# Measured: after an outside restart the new StartedAt is there, the
# RestartCount stays 0 (Docker 29.10.2; Podman 4.9.4 even sets a count
# back to 0), and a look between stop and start reads "not running".
# One of those starts the window again and is logged; a second one
# rolls back as before, under a reason of its own that refuses nothing
# (live repeat, 21.12.2026); a death is still a death.
_ALIVE = selfupdate.__dict__.get("ALIVE_SECONDS", 30)
e1 = drive("ext1")
checks["C3: one `docker restart` from outside at +9 s is no crash: the new "
       "version is kept"] = kept(e1) and e1.note is None and e1.rc == 0
checks["…the window starts again (the old one goes after the alive time "
       "counted from that restart, not from the first start)"] = (
    e1.rm_old_after is not None and e1.rm_old_after >= 9 + _ALIVE - 2)
checks["…and the helper log says so, once"] = (
    e1.log.count("restarted from outside") == 1)
e2 = drive("ext2")
checks["C3: a second restart from outside rolls back, as "
       "'restarted_outside'"] = (
    back(e2) and (e2.note or {}).get("reason") == getattr(
        selfupdate, "RESTARTED_OUTSIDE", "restarted_outside"))
eg = drive("gap")
checks["C3: a look in the gap between stop and start of an outside "
        "restart is repeated once, not 'exited'"] = (
    kept(eg) and eg.note is None)
eh = drive("ext1_hc", old="old_healthy")
checks["C3: the same with a healthcheck: kept once it says healthy after "
       "the restart"] = (
    kept(eh) and eh.note is None and eh.rm_old_after is not None
    and 9 <= eh.rm_old_after < 30)
egh = drive("gap_hc", old="old_healthy")
checks["C3: …and a gap with a healthcheck"] = kept(egh) and egh.note is None
es = drive("ext_slow", old="old_healthy")
checks["C3: a restart from outside does not extend the wait's own cap "
       "(280 s for ours)"] = (
    kept(es) and es.rm_old_after is not None
    and 280 <= es.rm_old_after < 290)
ri = drive("rise")
checks["C3: a rise of the RestartCount is 'restarted' at once, "
       "StartedAt or not"] = (
    back(ri) and (ri.note or {}).get("reason") == "restarted")
checks["C3: a new version that ends at once is still back in seconds"] = (
    back(crash) and crash.log.count("restarted from outside") == 0
    and "did not stay up (exited)" in crash.log)

# The question is about a container (--type container). With an image
# of the container's name, an inspect without a type answers for the
# image: the helper read "no answer" where the daemon had said "no such
# container", and waited out the cap before it rolled back.
ig = drive("vanish", images=["ds"])
checks["C3: an image called like the container does not turn 'gone' into "
       "'noanswer'"] = back(ig) and (ig.note or {}).get("reason") == "gone"
checks["C3: every inspect of the helper script is about a container"] = (
    bool(ig.calls_inspect)
    and all("--type" in a and a[a.index("--type") + 1] == "container"
            for a in ig.calls_inspect))

# ── taking the helper log at a start ─────────────────────────────────
_take = getattr(selfupdate, "take_helper_log", None)
_watch = getattr(selfupdate, "HELPER_WATCH_LINE", None)
tmp = tempfile.mkdtemp(prefix="f8take-")
try:
    lp = os.path.join(tmp, "selfupdate_helper.log")

    def _put(text, age=0):
        with open(lp, "w", encoding="utf-8") as f:
            f.write(text)
        if age:
            past = os.path.getmtime(lp) - age
            os.utime(lp, (past, past))

    def _took(text, age=0, **kw):
        _put(text, age)
        got = _take(lp, **kw) if _take else None
        return got, os.path.exists(lp)

    checks["the next start takes the log of a kept update, and it reports "
           "nothing"] = (
        _took(well_boot.log) == (well_boot.log, False)
        and "rolling back" not in well_boot.log)
    checks["a log from a helper without the watch line is taken as "
           "before"] = bool(_take and _took("newid\n") == ("newid\n", False))
    _watching = f"{_watch}\nnewid\n" if _watch else None
    checks["a log of a helper still watching stays where it is"] = bool(
        _watching and _took(_watching) == ("", True))
    _stale = (selfupdate.__dict__.get("HEALTH_WAIT_MAX", 900) + 300)
    checks["…unless nothing was written to it for longer than any watch "
           "(the helper went away)"] = bool(
        _watching and _took(_watching, age=_stale) == (_watching, False))
    _failed = (f"{_watch}\nError: unknown flag --x\n"
               "Selfupdate recreate failed — rolling back\nds\n")
    checks["a run that failed (#43) is taken and reported, watch line "
           "or not"] = bool(
        _watch and _took(_failed) == (_failed, False))
    checks["the rolled-back start takes the log whatever the helper "
           "still does"] = bool(
        _watching and _took(sick.log, wait_for_helper=False)
        == (sick.log, False))
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# ── F16: the helper writes h0 into its log, after the watch line ─────
# `<n>` watching itself after a cut-off watch follows the helper's rule
# for the healthcheck only where the old one was healthy before the stop,
# and reads that here. The log is cut where a reboot would cut it, right
# after `docker run -d` wrote the new container's id; the id must still
# be what `cut_off_watch` reads, not the h0 line.
_RID = "9f" * 32
_h0_line = getattr(selfupdate, "HELPER_H0_LINE", None)
_cut_health = getattr(selfupdate, "cut_off_health", None)
for _old, _shape, _want in (("old_healthy", "docker", "healthy"),
                            ("old_unhealthy", "docker", "unhealthy"),
                            ("old_none", "docker", "none"),
                            ("old_none", "podman", "none")):
    o = drive("up", old=_old, shape=_shape, run_id=_RID)
    _lines = o.log.splitlines()
    _at = (_lines.index(selfupdate.HELPER_WATCH_LINE)
           if selfupdate.HELPER_WATCH_LINE in _lines else -1)
    _cut = "\n".join(_lines[:_lines.index(_RID) + 1]) + "\n" if (
        _RID in _lines) else ""
    tmp = tempfile.mkdtemp(prefix="f16h0-")
    try:
        _cfg = types.SimpleNamespace(
            selfupdate_helper_log=os.path.join(tmp, "selfupdate_helper.log"))
        with open(_cfg.selfupdate_helper_log, "w", encoding="utf-8") as f:
            f.write(_cut)
        _read = (selfupdate.cut_off_watch(_cfg),
                 _cut_health(_cfg) if _cut_health else None)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    checks[f"F16 ({_old}, {_shape}): the helper writes the old one's health "
           f"before the stop on the line after its watch line"] = bool(
        _h0_line and kept(o) and 0 <= _at < len(_lines) - 1
        and _lines[_at + 1] == f"{_h0_line} {_want}")
    checks[f"F16 ({_old}, {_shape}): …a log cut after the run reads as the "
           f"new container's id and that health"] = _read == (_RID, _want)

# ── the wait, sized from the healthcheck ─────────────────────────────
hw = getattr(selfupdate, "health_wait", None)
checks["the wait for a verdict: ours 280 s, none 120 s, capped at 900 s"] = (
    hw is not None and hw(OUR_HC) == 280 and hw(None) == 120
    and hw({"Test": ["NONE"]}) == 120
    and hw({"Test": ["CMD", "x"], "Interval": 3600 * 10**9}) == 900)

# ── the start of the version that was rolled back to ─────────────────
_read = getattr(selfupdate, "read_rollback_note", None)
_msg = getattr(selfupdate, "rollback_message", None)
_mark = getattr(selfupdate, "mark_rolled_back", None)
from i18n import get_translator  # noqa: E402

tmp = tempfile.mkdtemp(prefix="f8boot-")
try:
    cfg = types.SimpleNamespace(
        selfupdate_rollback_file=os.path.join(tmp, "rb.json"),
        history_file=os.path.join(tmp, "history.json"))
    with open(cfg.selfupdate_rollback_file, "w") as f:
        json.dump(crash.note or {}, f)
    note = _read(cfg) if _read else None
    checks["the start reads the helper's note once"] = (
        note == crash.note and note is not None
        and not os.path.exists(cfg.selfupdate_rollback_file))
    with open(cfg.selfupdate_rollback_file, "w") as f:
        f.write('{"version": "3.0')
    checks["…and sets a note it cannot read aside, like the exit marker"] = (
        _read is not None and _read(cfg) is None
        and os.path.exists(cfg.selfupdate_rollback_file + ".damaged"))

    t = get_translator("en")
    text = _msg(t, note, "2.21.0", crash.log) if _msg and note else ""
    checks["the channels hear which version did not stay up and which runs"] = (
        "v3.0.1" in text and "v2.21.0" in text and "rolled back" in text)
    checks["…with the helper's reason and the new one's last lines"] = (
        "did not stay up (exited)" in text and "last words of ds" in text)
    _bare = _msg(t, note, "2.21.0") if _msg and note else ""
    checks["…and the reason from the note even when there is no log"] = (
        "did not stay up (exited)" in _bare)
    _long = ("\n".join(crash.log.strip().splitlines()[:3]) + "\n"
             + "\n".join(f"line {i} " + "x" * 60 for i in range(30)))
    _cut = _msg(t, note, "2.21.0", _long) if _msg and note else ""
    checks["…or when the last lines push the reason out of the 900 "
           "characters"] = (
        "did not stay up (exited)" in _cut and "line 29" in _cut)
    _odd = (_msg(t, {"version": "3.0.1", "reason": "x```\n@all"},
                 "2.21.0") if _msg else "@all")
    checks["…a reason that is no plain word stays out"] = (
        "@all" not in _odd and "```" not in _odd)
    checks["…a note without a version names the image instead"] = bool(
        _msg and "repo/ds:latest" in _msg(t, {"image": "repo/ds:latest"},
                                          "2.21.0"))
    for lang in ("de", "fr", "ja", "ar"):
        tt = get_translator(lang)
        s = _msg(tt, note, "2.21.0") if _msg and note else ""
        checks[f"…in {lang}, with both versions, not the English text"] = (
            "v3.0.1" in s and "v2.21.0" in s and "{" not in s
            and s != (_msg(t, note, "2.21.0") if _msg and note else ""))

    # The history row the self-update wrote before the swap.
    hctx = types.SimpleNamespace(config=cfg)
    selfupdate.save_history(hctx, "ds", "repo/ds:latest", "2026-11-01",
                            "2026-12-01")
    if _mark and note:
        _mark(cfg.history_file, note)
    else:
        # What the start did before F8: fill in its own version.
        import version as _v
        selfupdate.fill_in_version(cfg.history_file, _v.VERSION)
    row = json.load(open(cfg.history_file))[-1]
    checks["the history row is no success any more"] = row["success"] is False
    import weekly_report  # noqa: E402
    checks["…it says it was rolled back, so the weekly report counts it"] = bool(
        weekly_report._ROLLED_BACK.search(row["detail"])
        and "→ v3.0.1)" in row["detail"])
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# ── `noanswer` is no verdict (pre-tag audit P25) ─────────────────────
# The daemon never answered a single look: the message said the new
# version "did not stay up after it started", which is not known, and
# the image was left out of AUTO_SELFUPDATE until a newer one came.
_t_en2 = get_translator("en")
_na = {"version": "3.0.1", "image": "repo/ds:latest", "image_id": NEW_ID,
       "reason": "noanswer"}
_na_text = selfupdate.rollback_message(_t_en2, _na, "2.21.0")
checks["F9 P25: a rollback for noanswer says the connection did not "
       "answer, not that the new version did not stay up"] = (
    _na_text.startswith(_t_en2("selfupdate_not_alive_noanswer",
                               new="v3.0.1", old="v2.21.0"))
    and "did not stay up after it started" not in _na_text)
checks["…a verdict still says it did not stay up"] = (
    selfupdate.rollback_message(_t_en2, dict(_na, reason="exited"),
                                "2.21.0").startswith(
        _t_en2("selfupdate_not_alive", new="v3.0.1", old="v2.21.0")))
tmp = tempfile.mkdtemp(prefix="f9refused-")
try:
    _rcfg = types.SimpleNamespace(
        selfupdate_refused_file=os.path.join(tmp, "refused.json"))
    checks["F9 P25: noanswer does not put the image on the skip list"] = (
        selfupdate.remember_refused(_rcfg, _na) is False
        and not os.path.exists(_rcfg.selfupdate_refused_file))
    _each = {why: selfupdate.remember_refused(_rcfg, dict(_na, reason=why))
             for why in ("exited", "restarted", "unhealthy", "gone")}
    checks["…every verdict does (exited, restarted, unhealthy, gone)"] = (
        all(_each.values())
        and selfupdate.refused_image(_rcfg) == NEW_ID)
finally:
    shutil.rmtree(tmp, ignore_errors=True)
checks["F9 P25: noanswer in all 16 languages, with both versions"] = all(
    "{new}" in d.get("selfupdate_not_alive_noanswer", "")
    and "{old}" in d.get("selfupdate_not_alive_noanswer", "")
    for d in (json.load(open(f, encoding="utf-8")) for f in sorted(
        __import__("glob").glob(os.path.join(os.path.dirname(__file__),
                                             "..", "app", "lang",
                                             "*.json"))))) and len(
    __import__("glob").glob(os.path.join(os.path.dirname(__file__), "..",
                                         "app", "lang", "*.json"))) == 16

# ── which history row a rollback marks (pre-tag audit P10, P23) ──────
tmp = tempfile.mkdtemp(prefix="f9hist-")
try:
    hp = os.path.join(tmp, "history.json")

    def _rows(*details):
        json.dump([{"timestamp": "2026-12-0%d 03:00:00" % (i + 1),
                    "container": "ds", "image": "repo/ds:latest",
                    "success": True, "detail": d}
                   for i, d in enumerate(details)], open(hp, "w"))

    # The new version reached its own start and filled in its version
    # before the helper rolled it back (unhealthy, F8).
    _rows("OK (selfupdate v2.21.0 → v3.0.1)")
    selfupdate.mark_rolled_back(hp, {"version": "3.0.1"})
    _r = json.load(open(hp))[-1]
    checks["F9 P10: a row the new version filled in (→ v3.0.1) is marked "
           "rolled back"] = (
        _r["success"] is False and _r["detail"].endswith("— rolled back"))
    # Only the last such row: three earlier good self-updates stay good.
    _rows("OK (selfupdate v2.18.0 → v2.19.0)",
          "OK (selfupdate v2.19.0 → v2.20.0)",
          "OK (selfupdate v2.20.0 → v2.21.0)",
          "OK (selfupdate v2.21.0 → ?)")
    selfupdate.mark_rolled_back(hp, {"version": "3.0.1"})
    _h = json.load(open(hp))
    checks["F9 P23: only the last self-update row is marked, the earlier "
           "good ones stay good"] = (
        [r["success"] for r in _h] == [True, True, True, False]
        and _h[-1]["detail"].endswith("— rolled back"))
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# ── the wait follows the container's own healthcheck (P24) ───────────
# A compose override of the image's check (here: 120 s, 3 retries) is in
# the container's Config.Healthcheck; the wait is sized from it too.
_OVERRIDE = dict(OUR_HC, Interval=120 * 10**9)
_tmp24 = tempfile.mkdtemp(prefix="f9hc-")
try:
    _s24 = _script(_tmp24, hc=OUR_HC, own_hc=_OVERRIDE)
finally:
    shutil.rmtree(_tmp24, ignore_errors=True)
_want24 = selfupdate.health_wait(OUR_HC, _OVERRIDE)
checks["F9 P24: the helper waits as long as the container's own "
       "healthcheck needs (520 s), not the image's (280 s)"] = (
    _want24 == 520 and f"while [ $w -lt {_want24} ]" in _s24)

# ── main.py's start, read as a tree ──────────────────────────────────
_main = open(os.path.join(os.path.dirname(__file__), "..", "app", "main.py"),
             encoding="utf-8").read()
tree = ast.parse(_main)


def _calls(node, attr):
    return [c for c in ast.walk(node) if isinstance(c, ast.Call)
            and isinstance(c.func, ast.Attribute) and c.func.attr == attr]


def _ifs_on(name):
    """`if <name>:` blocks."""
    return [n for n in ast.walk(tree) if isinstance(n, ast.If)
            and isinstance(n.test, ast.Name) and n.test.id == name]


checks["main reads the note at the start"] = bool(
    _calls(tree, "read_rollback_note_for"))
_rb = _ifs_on("rolled_back")
checks["…a rolled-back start reports no hard kill"] = any(
    isinstance(s, ast.Assign) and getattr(s.targets[0], "id", "") == "hard_kill"
    and isinstance(s.value, ast.Constant) and s.value.value is False
    for i in _rb for s in i.body)
checks["…marks the history row instead of filling in its own version"] = any(
    _calls(ast.Module(body=i.body, type_ignores=[]), "mark_rolled_back")
    and _calls(ast.Module(body=i.orelse, type_ignores=[]),
               "settle_history_row")
    for i in _rb)
checks["…and announces the rollback where the restart was announced"] = any(
    any(isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
        and c.func.id == "boot_announce" and c.args and isinstance(c.args[0], ast.Call)
        and getattr(c.args[0].func, "attr", "") == "rollback_message"
        for c in ast.walk(i))
    for i in _rb)
checks["…and does not call going back an update in the what's-new note"] = any(
    isinstance(n, ast.If)
    and any(isinstance(v, ast.UnaryOp) and isinstance(v.op, ast.Not)
            and getattr(v.operand, "id", "") == "rolled_back"
            for v in ast.walk(n.test))
    and any(isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
            and c.func.id == "_whatsnew"
            for b in n.body for c in ast.walk(b))
    for n in ast.walk(tree))

_takes = _calls(tree, "take_helper_log")


def _waits(c):
    """False when the call says `wait_for_helper=False`."""
    return not any(k.arg == "wait_for_helper"
                   and isinstance(k.value, ast.Constant)
                   and k.value.value is False for k in c.keywords)


_rb_takes = [c for i in _rb for c in _calls(i, "take_helper_log")]
checks["…the rolled-back start takes the helper log without waiting"] = bool(
    _rb_takes and not any(_waits(c) for c in _rb_takes))
checks["…every other start leaves it while the helper still watches"] = (
    len(_takes) > len(_rb_takes)
    and all(_waits(c) for c in _takes if c not in _rb_takes))
# P32: main.py's own call, run: it marks the row in the history file it
# was handed. Only an AST check stood here, which a call handed the
# wrong file passed.
import srcslice  # noqa: E402
_hblock = srcslice.section(
    _main, "    try:\n        from version import VERSION as _NEW_VERSION\n",
    "    # One-shot migration",
    label="main.py: the history fixup at the start")
tmp = tempfile.mkdtemp(prefix="f9main-")
try:
    _hp = os.path.join(tmp, "history.json")
    json.dump([{"timestamp": "2026-12-02 03:00:00", "container": "ds",
                "image": "repo/ds:latest", "success": True,
                "detail": f"OK (selfupdate v{__import__("version").VERSION} → ?)"}], open(_hp, "w"))
    if _hblock is not None:
        import textwrap as _tw  # noqa: E402
        exec(compile(_tw.dedent(_hblock), "<main.py>", "exec"), {
            "selfupdate": selfupdate, "rolled_back": {"version": "3.0.1"},
            "self_name": "ds", "self_id": "", "pair": {}, "_helper_base": "ds",
            "config": types.SimpleNamespace(
                history_file=_hp,
                selfupdate_helper_log=os.path.join(tmp, "helper.log"),
                selfupdate_rollback_file=os.path.join(tmp, "rb.json"))})
    _row = json.load(open(_hp))[-1]
    checks["F9 P32: main.py's rolled-back start marks the history row "
           "itself (run, not read)"] = (
        _hblock is not None and _row["success"] is False
        and _row["detail"].endswith("— rolled back"))
finally:
    shutil.rmtree(tmp, ignore_errors=True)
checks["…and nothing in main removes the helper log by hand any more"] = not [
    c for c in _calls(tree, "unlink")
    if any(("helper_log" in ast.unparse(a) or "_hlog" in ast.unparse(a))
           for a in c.args)]

# ── a self-update asked for in private stays private when rolled back ──
# #63: a Discord /selfupdate asked for privately is answered by direct
# message, and the channel hears nothing — the marker carries who asked.
# For `unhealthy`, and for anything that goes wrong after the new
# version's start, that start consumes the marker, and the start rolled
# back to found none: the rollback words — both versions and the new
# container's last lines — went to the channel (F8 review, probe on
# fa8b4da). So the helper's note carries who asked, and what runs here
# is main.py's own marker block, cut out of the source.
import srcslice  # noqa: E402
import textwrap  # noqa: E402
from recovery import consume_marker  # noqa: E402

ASKER = {"discord_user": "123"}
priv = drive("hc_unhealthy", old="old_healthy", boot="inspect",
             reply_to=ASKER)
checks["a private self-update that is rolled back: the note says who "
       "asked"] = back(priv) and (priv.note or {}).get("reply_to") == ASKER

_mblock = srcslice.section(
    _main, "    selfupdate_restart = False\n",
    "    # A self-update is not an external signal",
    label="main.py: the self-update marker at the start")


def _start(marker_path, note):
    """main.py's marker block, run as one start runs it: the reply-to
    it leaves, or "no block" when it could not be cut out."""
    if _mblock is None:
        return "no block"
    # `self_id`, `_helper_base`: who I am, which main.py knows by then;
    # nobody here, so no marker is one of my own.
    ns = {"consume_marker": consume_marker, "selfupdate": selfupdate,
          "rolled_back": note, "self_id": "", "_helper_base": "",
          "config": types.SimpleNamespace(selfupdate_marker_file=marker_path)}
    exec(compile(textwrap.dedent(_mblock), "<main.py>", "exec"), ns)
    return ns.get("selfupdate_reply_to")


tmp = tempfile.mkdtemp(prefix="f8priv-")
try:
    mpath = os.path.join(tmp, "selfupdate_restart.json")
    mctx = types.SimpleNamespace(
        config=types.SimpleNamespace(selfupdate_marker_file=mpath))
    selfupdate.write_marker(mctx, "repo/ds:latest", reply_to=ASKER)
    _new_start = _start(mpath, None)
    _back_start = _start(mpath, priv.note)
    checks["…the new version's start, which comes first, answers the "
           "asker (and consumes the marker)"] = (
        _new_start == ASKER and not os.path.exists(mpath))
    checks["…and the start rolled back to answers the asker too"] = (
        _back_start == ASKER)
    selfupdate.write_marker(mctx, "repo/ds:latest")
    _start(mpath, None)
    checks["…a public one rolled back answers nobody in private"] = (
        _start(mpath, sick.note) is None)
    checks["…nor does a note whose reply_to is no mapping"] = (
        _start(mpath, dict(priv.note or {}, reply_to="123")) is None)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# Then the words themselves, through main.py's own boot_announce.
import discord_bot  # noqa: E402
from notifier import DISCORD_CHANNELS  # noqa: E402

_fns = {n.name: textwrap.dedent(ast.get_source_segment(_main, n))
        for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
        and n.name in ("boot_announce", "deliver_private")}
_said, _dms = [], []
if len(_fns) == 2 and _t_en:
    _bns = {"t": _t_en, "config": types.SimpleNamespace(),
            "notifier": types.SimpleNamespace(has_channels=lambda: False),
            "bot": types.SimpleNamespace(
                announce_urgent=lambda text, skip=(): _said.append(
                    (text, tuple(skip)))),
            "selfupdate_reply_to": (_back_start if isinstance(_back_start, dict)
                                    else None)}
    for _n in ("deliver_private", "boot_announce"):
        exec(compile(_fns[_n], "<main.py>", "exec"), _bns)
    _real_dm = discord_bot.send_private
    discord_bot.send_private = (
        lambda config, user, text, log=print: _dms.append((user, text)) or True)
    try:
        _bns["boot_announce"](selfupdate.rollback_message(
            _t_en, priv.note, "2.21.0", priv.log), reply=True)
    finally:
        discord_bot.send_private = _real_dm
checks["…so its words stay out of the Discord channels"] = bool(
    _said and all(set(DISCORD_CHANNELS) <= set(sk) for _, sk in _said))
checks["…and reach the asker as a direct message, reason included"] = (
    len(_dms) == 1 and _dms[0][0] == "123"
    and "did not stay up (unhealthy)" in _dms[0][1])

# ── AUTO_SELFUPDATE does not take the same image again ───────────────
# After a rollback the tag still points at the image that did not stay
# up, and `check_selfupdate_auto` compared only the running id with the
# pulled one: every scheduled tick swapped again, up to 280 s on the
# failing version and another rollback message each time. The start
# rolled back to remembers the image id from the note; the automatic
# check leaves that image alone until the tag moves on. /selfupdate
# still takes it — that is somebody asking.
import contextlib  # noqa: E402
import io  # noqa: E402
import telegram_bot  # noqa: E402
import version as _version  # noqa: E402


def _auto(cfg, new_id):
    """The real `_check_selfupdate_auto_locked` after a pull that found
    `new_id`. (swapped, printed)."""
    swapped = []
    fake = types.SimpleNamespace(
        t=lambda k, **kw: f"<{k}>", config=cfg,
        announce_urgent=lambda *a, **k: None,
        _selfupdate_ctx=lambda: fake)

    def run(args, **kw):
        if args[:2] == ["docker", "pull"]:
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[:2] == ["docker", "inspect"]:
            return types.SimpleNamespace(
                returncode=0, stdout=f"{new_id}||2026-12-02T00:00:00Z",
                stderr="")
        return types.SimpleNamespace(returncode=1, stdout="", stderr="")

    def _swap(*a, **k):
        swapped.append(a)
        a[0]._swap_in_flight = True

    saved = (telegram_bot.subprocess, _UC.__dict__["inspect_self"],
             _UC.__dict__["image_version_label"], selfupdate.swap,
             selfupdate.save_history, _version.VERSION)
    telegram_bot.subprocess = types.SimpleNamespace(run=run)
    _UC.inspect_self = staticmethod(lambda *a, **k: {
        "Config": {"Image": "repo/ds:latest"}, "Image": "sha256:old",
        "Created": "2026-11-29T00:00:00Z", "Name": "/ds"})
    _UC.image_version_label = staticmethod(lambda *a, **k: "3.0.1")
    selfupdate.swap = _swap
    selfupdate.save_history = lambda *a, **k: None
    _version.VERSION = "3.0.0"
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            telegram_bot.TelegramBot._check_selfupdate_auto_locked(fake)
    finally:
        (telegram_bot.subprocess, _UC.inspect_self, _UC.image_version_label,
         selfupdate.swap, selfupdate.save_history, _version.VERSION) = saved
    return bool(swapped), out.getvalue()


_remember = getattr(selfupdate, "remember_refused", None)
tmp = tempfile.mkdtemp(prefix="f8auto-")
try:
    acfg = types.SimpleNamespace(
        deferred_check_file=os.devnull,
        selfupdate_refused_file=os.path.join(tmp, "refused.json"))
    _sw0, _ = _auto(acfg, NEW_ID)
    checks["AUTO_SELFUPDATE takes a new image when nothing was rolled "
           "back"] = _sw0
    if _remember:
        _remember(acfg, crash.note)
    _sw1, _log1 = _auto(acfg, NEW_ID)
    checks["…after a rollback it leaves that image alone on the next tick"] = (
        _remember is not None and not _sw1)
    checks["…and the log says why"] = "rolled back" in _log1
    _sw2, _ = _auto(acfg, NEWER_ID)
    checks["…the next image the tag points to is taken again"] = _sw2
    _sw3, _ = _auto(types.SimpleNamespace(deferred_check_file=os.devnull),
                    NEW_ID)
    checks["…a config without the file is no reason to stop"] = _sw3
    with open(acfg.selfupdate_refused_file, "w") as f:
        f.write("{")
    _sw4, _ = _auto(acfg, NEW_ID)
    checks["…nor is a file that cannot be read"] = _sw4
finally:
    shutil.rmtree(tmp, ignore_errors=True)
checks["…and main.py's rolled-back start remembers the image"] = any(
    _calls(ast.Module(body=i.body, type_ignores=[]), "remember_refused")
    for i in _rb)

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
