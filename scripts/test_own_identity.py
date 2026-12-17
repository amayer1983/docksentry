#!/usr/bin/env python3
"""Docksentry always knows which container it is.

On Podman the new version inherits HOSTNAME=<short id of the container it
was created from> in its environment, so while `<n>_old` exists, $HOSTNAME
names `<n>_old`. Everything that asked $HOSTNAME first took the new
version for `<n>_old`: the single-instance check stepped down for ever,
the helper gates asked for the wrong helper, the guard against stopping
ourselves was blind.

The order now: the id in the root field of the /etc/hostname mount in
/proc/self/mountinfo, then /etc/hostname and $HOSTNAME only when they look
like an id and (for $HOSTNAME) the container found has my real hostname,
then a scan over Config.Hostname that must have exactly one match.

Real functions (`resolve_own_id`, `_own_container_name`,
`inspect_self`, `single_instance.check`, `_would_kill_self`,
`selfupdate.helper_gate`, `_build_run_args`), the container daemon stood
in. Exits non-zero on any failure.
"""
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import subprocess
import time
import types

APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
sys.path.insert(0, APP)

import container_backend  # noqa: E402
import selfupdate  # noqa: E402
import single_instance  # noqa: E402
import update_checker  # noqa: E402
from update_checker import UpdateChecker  # noqa: E402

NEW_ID = "ab" * 32            # me, `ds`
OLD_ID = "cd" * 32            # `ds_old`, the one I was created from
OTHER_ID = "ef" * 32
STR = "12" * 32               # a storage driver id, never a container id
DATA = "/srv/ds-data"

checks = {}


class CP:
    def __init__(self, rc, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def ins(name, cid, hostname=None, running=True, env=(), policy="always"):
    return {"Id": cid, "Name": "/" + name, "Image": "sha256:" + "1" * 64,
            "Created": "2026-01-01T00:00:00Z",
            "Config": {"Hostname": hostname if hostname is not None
                       else cid[:12], "Env": list(env), "Image": "ds:1"},
            "State": {"Running": running, "Restarting": False},
            "HostConfig": {"RestartPolicy": {"Name": policy}},
            "Mounts": [{"Source": DATA, "Destination": "/data"}]}


class Daemon(container_backend.ContainerBackend):
    """The daemon stood in: inspect (by name, id or id prefix, with a
    format), ps, update --restart, stop."""
    cli_binary = "docker"

    def __init__(self, *containers):
        self.c = {x["Name"].lstrip("/"): x for x in containers}
        self.calls = []

    def find(self, ref):
        for name, c in self.c.items():
            if ref in (name, "/" + name, c["Id"]) or (
                    len(ref) >= 12 and c["Id"].startswith(ref)):
                return c
        return None

    @staticmethod
    def _dig(obj, path):
        for part in path.split("."):
            obj = obj.get(part) if isinstance(obj, dict) else None
        if isinstance(obj, bool):
            return "true" if obj else "false"
        return "" if obj is None else str(obj)

    def run(self, args, *, timeout=None, **kw):
        args = list(args)
        self.calls.append(args)
        verb = args[0]
        if verb == "ps":
            return CP(0, "".join(c["Id"] + "\n" for c in self.c.values()
                                 if c["State"]["Running"]))
        if verb == "inspect":
            rest, fmt, i = [], None, 1
            while i < len(args):
                if args[i] == "--format":
                    fmt, i = args[i + 1], i + 2
                elif args[i] == "--type":
                    i += 2
                else:
                    rest.append(args[i])
                    i += 1
            out = []
            for ref in rest:
                c = self.find(ref)
                if c is None:
                    return CP(1, "", f"Error: No such object: {ref}")
                if fmt is None:
                    out.append(c)
                else:
                    out.append(re.sub(
                        r"\{\{\.([A-Za-z.]+)\}\}",
                        lambda m: self._dig(c, m.group(1)), fmt))
            if fmt is None:
                return CP(0, json.dumps(out))
            return CP(0, "\n".join(out) + "\n")
        if verb == "update":
            self.find(args[-1])["HostConfig"]["RestartPolicy"]["Name"] = \
                args[args.index("--restart") + 1]
            return CP(0, args[-1])
        if verb == "stop":
            self.find(args[-1])["State"]["Running"] = False
            return CP(0, args[-1])
        return CP(1, "", "not stood in: " + verb)

    def stopped(self, name):
        return [a for a in self.calls if a[0] == "stop" and a[-1] == name]


def mountinfo(cid, extra=""):
    """What /proc/self/mountinfo holds for the /etc/hostname bind mount,
    as measured on Docker and Podman; `extra` goes into the options, as
    the nested storage does."""
    return (
        "1100 1000 0:50 / / rw,relatime - overlay overlay "
        f"rw,lowerdir=/x,upperdir=/var/lib/containers/storage/overlay/"
        f"{STR}/diff,workdir=/var/lib/containers/storage/overlay/{STR}/work"
        f"{extra}\n"
        f"1111 1100 8:1 /var/lib/docker/containers/{cid}/resolv.conf "
        "/etc/resolv.conf rw,relatime - ext4 /dev/sda1 rw\n"
        f"1112 1100 8:1 /var/lib/docker/containers/{cid}/hostname "
        f"/etc/hostname rw,relatime - ext4 /dev/sda1 rw{extra}\n"
        f"1113 1100 8:1 /var/lib/docker/containers/{cid}/hosts "
        "/etc/hosts rw,relatime - ext4 /dev/sda1 rw\n")


class World:
    """The facts of one case: what the files and the environment say."""
    def __init__(self, daemon, mount=None, etc_hostname=None, env_host=None,
                 real_host=None, mount_extra=""):
        self.daemon = daemon
        self.files = {}
        if mount is not None:
            self.files["/proc/self/mountinfo"] = (
                mount if "\n" in mount or not re.fullmatch(r"[0-9a-f]{64}",
                                                           mount)
                else mountinfo(mount, mount_extra))
        if etc_hostname is not None:
            self.files["/etc/hostname"] = etc_hostname + "\n"
        self.env_host = env_host
        self.real_host = real_host

    def __enter__(self):
        self.saved = (container_backend.default_backend,
                      os.environ.get("HOSTNAME"),
                      getattr(update_checker, "_read_file", None),
                      getattr(update_checker, "_real_hostname", None))
        container_backend.default_backend = lambda: self.daemon
        update_checker._cb.default_backend = lambda: self.daemon
        if self.env_host is None:
            os.environ.pop("HOSTNAME", None)
        else:
            os.environ["HOSTNAME"] = self.env_host

        def read_file(path):
            if path not in self.files:
                raise OSError(path)
            return self.files[path]
        update_checker._read_file = read_file
        update_checker._real_hostname = lambda: self.real_host or ""
        getattr(update_checker, "_OWN_AMBIGUOUS_LOGGED", set()).clear()
        return self

    def __exit__(self, *a):
        container_backend.default_backend = self.saved[0]
        update_checker._cb.default_backend = self.saved[0]
        if self.saved[1] is None:
            os.environ.pop("HOSTNAME", None)
        else:
            os.environ["HOSTNAME"] = self.saved[1]
        if self.saved[2] is not None:
            update_checker._read_file = self.saved[2]
        if self.saved[3] is not None:
            update_checker._real_hostname = self.saved[3]


def quiet(fn, *a, **kw):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        r = fn(*a, **kw)
    return r, buf.getvalue()


class Stalled(Daemon):
    """A daemon that does not answer its first `n` calls (timeouts)."""
    def __init__(self, n, *containers):
        super().__init__(*containers)
        self.stall = n

    def run(self, args, *, timeout=None, **kw):
        if self.stall > 0:
            self.stall -= 1
            self.calls.append(list(args))
            raise subprocess.TimeoutExpired(args, timeout or 1)
        return super().run(args, timeout=timeout, **kw)


def podman_pair(old_running=True):
    """Podman after a self-update: `ds` (me) created from `ds_old`, and
    the HOSTNAME in my environment is still the short id of `ds_old`."""
    me = ins("ds", NEW_ID, env=[f"HOSTNAME={OLD_ID[:12]}"])
    old = ins("ds_old", OLD_ID, running=old_running)
    return Daemon(me, old)


def checker_for(daemon):
    c = UpdateChecker.__new__(UpdateChecker)
    c._backend = daemon
    return c


def main():
    # 1. Stale HOSTNAME of an existing `ds_old`, the right id in mountinfo.
    d = podman_pair()
    with World(d, mount=NEW_ID, etc_hostname=NEW_ID[:12],
               env_host=OLD_ID[:12], real_host=NEW_ID[:12]):
        got = UpdateChecker.resolve_own_id()
        name = checker_for(d)._own_container_name()
    checks["stale HOSTNAME + mountinfo: I am the id in mountinfo"] = \
        got == NEW_ID
    checks["stale HOSTNAME + mountinfo: my name is ds"] = name == "ds"
    d = podman_pair()
    with World(d, mount=NEW_ID, env_host=OLD_ID[:12], real_host=NEW_ID[:12]):
        local = selfupdate._own_name_local(d.run)
    checks["helper gates: _own_name_local says ds, not ds_old"] = (
        local == "ds")

    # 2. The same through single_instance.check: `ds` stops `ds_old`.
    d = podman_pair()
    cfg = types.SimpleNamespace(
        data_dir="/data", selfupdate_helper_log=os.path.join(
            tempfile.mkdtemp(), "none.log"),
        last_exit_file="", docker_stop_timeout=5)
    with World(d, mount=NEW_ID, env_host=OLD_ID[:12], real_host=NEW_ID[:12]):
        res, _ = quiet(single_instance.check, cfg, d)
    checks["single_instance: ds stops ds_old, no step-down"] = (
        not res.get("step_down") and res.get("stopped") is True
        and res.get("name") == "ds" and bool(d.stopped("ds_old"))
        and not d.stopped("ds"))

    # 3. The guard refuses a stop of `ds` with a stale HOSTNAME.
    d = podman_pair()
    with World(d, mount=NEW_ID, env_host=OLD_ID[:12], real_host=NEW_ID[:12]):
        c = checker_for(d)
        kills_me = c._would_kill_self("ds")
        kills_old = c._would_kill_self("ds_old")
    checks["self guard: a stop of ds is refused"] = kills_me is True
    checks["self guard: a stop of ds_old is not"] = kills_old is False

    # 4. Two containers with the same hostname (host network) and nothing
    #    else to go by: "" and one log line.
    a = ins("a", "11" * 32, hostname="box")
    b = ins("b", "22" * 32, hostname="box")
    d = Daemon(a, b)
    with World(d, env_host="box", real_host="box"):
        got, out = quiet(UpdateChecker.resolve_own_id)
        got2, out2 = quiet(UpdateChecker.resolve_own_id)
    checks["two with the same hostname: unknown"] = got == "" and got2 == ""
    checks["two with the same hostname: one log line"] = (
        len([x for x in out.splitlines() if "tell" in x or "apart" in x]) == 1
        and "apart" not in out2)

    # 5. A foreign 64-hex in the mount options: the id from field 4.
    d = podman_pair()
    with World(d, mount=NEW_ID, env_host=None, real_host="zz",
               mount_extra=f",foreign={OTHER_ID}"):
        got = UpdateChecker.resolve_own_id()
    checks["foreign 64-hex in the options: field 4 wins"] = got == NEW_ID
    # ... and a line whose OTHER fields hold a 64-hex is not read.
    d = podman_pair()
    odd = (f"1112 1100 8:1 /nothing/{OTHER_ID}/x /etc/hostname rw - ext4 "
           f"/dev/sda1 rw,{OLD_ID}\n")
    with World(d, mount=odd, env_host=None, real_host="zz"):
        got = UpdateChecker.resolve_own_id()
    checks["no 64-hex path part in the root: not taken"] = got == ""

    # 6. /etc/hostname from the host, a container of that name: not taken.
    host = ins("myhost", "33" * 32, hostname="other")
    me = ins("ds", NEW_ID, hostname="somewhere")
    d = Daemon(host, me)
    with World(d, etc_hostname="myhost", env_host="nonsense",
               real_host="somewhere"):
        got = UpdateChecker.resolve_own_id()
    checks["/etc/hostname with a container's name: not taken"] = (
        got == NEW_ID)

    # 7. Stale HOSTNAME, no mountinfo, no /etc/hostname: not `ds_old`.
    d = podman_pair()
    with World(d, env_host=OLD_ID[:12], real_host=NEW_ID[:12]):
        got = UpdateChecker.resolve_own_id()
    checks["stale HOSTNAME without mountinfo: not ds_old"] = got == NEW_ID

    # 7b. The daemon stalls through the resolver (5+5+5+10 s of timeouts)
    #     and is back later: a stale $HOSTNAME must not name `ds_old`,
    #     and a no-answer must not stay cached.
    d = Stalled(4, *podman_pair().c.values())
    with World(d, mount=NEW_ID, etc_hostname=NEW_ID[:12],
               env_host=OLD_ID[:12], real_host=NEW_ID[:12]):
        c = checker_for(d)
        first, _ = quiet(c._own_container_name)
        blind = c._would_kill_self("ds")
        d2 = Stalled(4, *podman_pair().c.values())
        local = selfupdate._own_name_local(d2.run)
        d.stall = 0
        c._own_id_failed_at = time.monotonic() - 31
        c._own_name_failed_at = time.monotonic() - 31
        later, _ = quiet(c._own_container_name)
        guard = c._would_kill_self("ds")
    checks["stalled daemon + stale HOSTNAME: not ds_old"] = (
        first in ("", None) and local in ("", None))
    checks["stalled daemon: the no-answer is not kept, ds when back"] = (
        later == "ds" and guard is True and blind is False)

    # 8. Odd or unreadable mountinfo falls through, no exception.
    d = podman_pair()
    with World(d, mount="garbage\n\x00\n", etc_hostname=NEW_ID[:12],
               env_host=None, real_host=NEW_ID[:12]):
        got = UpdateChecker.resolve_own_id()
    checks["odd mountinfo: falls through to /etc/hostname"] = got == NEW_ID
    d = podman_pair()
    with World(d, env_host=None, real_host=NEW_ID[:12]):
        got = UpdateChecker.resolve_own_id()
    checks["no files at all: the scan finds me"] = got == NEW_ID

    # 9. QNAP (#41): a hostname inspect does not know, one scan match.
    me = ins("ds", NEW_ID, hostname="qnap-ds")
    d = Daemon(me, ins("x", "44" * 32, hostname="x"))
    with World(d, env_host="qnap-ds", real_host="qnap-ds"):
        got = UpdateChecker.resolve_own_id()
    checks["QNAP: the scan still finds me"] = got == NEW_ID
    # $HOSTNAME only when nothing matched the real hostname.
    with World(d, env_host="qnap-ds", real_host="not-matching"):
        got = UpdateChecker.resolve_own_id()
    checks["QNAP: $HOSTNAME scan when the real one matched nothing"] = (
        got == NEW_ID)

    # 10. --hostname install: HOSTNAME=foo, the mount names me.
    me = ins("ds", NEW_ID, hostname="foo", env=["HOSTNAME=foo"])
    d = Daemon(me, ins("other", "55" * 32, hostname="foo2"))
    with World(d, mount=NEW_ID, etc_hostname="foo", env_host="foo",
               real_host="foo"):
        got = UpdateChecker.resolve_own_id()
    checks["--hostname install resolves"] = got == NEW_ID

    # 11. A self-update from a `ds_old` beside a running `ds`: refused.
    d = Daemon(ins("ds_old", OLD_ID), ins("ds", NEW_ID))
    check = getattr(selfupdate, "old_beside_running", None)
    refused = check(d.run, "ds_old") if check else None
    checks["gate: ds_old beside a running ds is refused"] = refused is True
    d2 = Daemon(ins("ds_old", OLD_ID), ins("ds", NEW_ID, running=False))
    checks["gate: ds is down: not refused"] = (
        check is not None and check(d2.run, "ds_old") is False)
    d3 = Daemon(ins("ds_old", OLD_ID))
    checks["gate: no ds at all: not refused"] = (
        check is not None and check(d3.run, "ds_old") is False)
    checks["gate: I am ds: not refused"] = (
        check is not None and check(d.run, "ds") is False)
    checks["gate: the daemon does not answer: not refused"] = (
        check is not None and check(
            lambda *a, **k: (_ for _ in ()).throw(OSError("down")),
            "ds_old") is False)

    # 11b. Real hostname and $HOSTNAME point at different containers: the
    #      real one wins.
    me = ins("ds", NEW_ID, hostname="real-one")
    other = ins("other", "66" * 32, hostname="env-one")
    d = Daemon(other, me)
    with World(d, env_host="env-one", real_host="real-one"):
        got = UpdateChecker.resolve_own_id()
    checks["scan: the real hostname before $HOSTNAME"] = got == NEW_ID

    # 11c. The gate in both doors: nothing is pulled, one sentence / one
    #      log line.
    import telegram_bot
    from i18n import get_translator
    d = Daemon(ins("ds_old", OLD_ID, env=[f"HOSTNAME={OLD_ID[:12]}"]),
               ins("ds", "99" * 32, hostname="ds-new"))
    pulls = []

    def no_pull(cmd, *a, **k):
        pulls.append(cmd)
        raise RuntimeError("stopped here: would pull")
    said = []
    t = get_translator("en")
    ctx = types.SimpleNamespace(
        config=cfg, t=t, send_message=lambda text, **k: said.append(text))
    saved_run = (selfupdate.subprocess.run, telegram_bot.subprocess.run)
    selfupdate.subprocess.run = telegram_bot.subprocess.run = no_pull
    try:
        with World(d, mount=OLD_ID, env_host=OLD_ID[:12],
                   real_host=OLD_ID[:12]):
            try:
                _, _out = quiet(selfupdate.run, ctx, None)
            except Exception as e:                      # noqa: BLE001
                _out = f"raised {e}"
            bot = telegram_bot.TelegramBot.__new__(telegram_bot.TelegramBot)
            bot.config = cfg
            try:
                res, out2 = quiet(bot._check_selfupdate_auto_locked)
            except Exception as e:                      # noqa: BLE001
                res, out2 = None, f"raised {e!r}"
    finally:
        selfupdate.subprocess.run, telegram_bot.subprocess.run = saved_run
    checks["self-update from ds_old beside ds: nothing pulled"] = not pulls
    checks["/selfupdate: one sentence that names both"] = (
        len(said) == 1 and "ds_old" in said[0] and "ds" in said[0]
        and "beside" in said[0])
    checks["automatic check: refuses with one log line"] = (
        res is False and out2.count("beside") == 1)

    # 12. _build_run_args: HOSTNAME=<own short id> is dropped, a chosen
    #     one stays.
    def env_of(cfg_env, hostname):
        cfg = {"Config": {"Hostname": hostname, "Env": cfg_env,
                          "Image": "ds:1"},
               "HostConfig": {"NetworkMode": "default"}, "Name": "/ds",
               "Id": NEW_ID}
        args = UpdateChecker._build_run_args(cfg, "ds:2", "ds")
        return [args[i + 1] for i, a in enumerate(args) if a == "-e"]
    short = NEW_ID[:12]
    checks["_build_run_args drops HOSTNAME=<own short id>"] = (
        f"HOSTNAME={short}" not in env_of([f"HOSTNAME={short}", "A=1"],
                                         short))
    checks["_build_run_args keeps the other env"] = (
        "A=1" in env_of([f"HOSTNAME={short}", "A=1"], short))
    checks["_build_run_args keeps HOSTNAME=myhost"] = (
        "HOSTNAME=myhost" in env_of(["HOSTNAME=myhost"], "myhost"))
    checks["_build_run_args drops a stale 12-hex HOSTNAME when the "
           "hostname is my own short id"] = (
        f"HOSTNAME={OLD_ID[:12]}" not in env_of(
            [f"HOSTNAME={OLD_ID[:12]}", "A=1"], short))
    checks["_build_run_args keeps the other env next to a stale id"] = (
        "A=1" in env_of([f"HOSTNAME={OLD_ID[:12]}", "A=1"], short))
    checks["_build_run_args keeps a 12-hex HOSTNAME that is not mine"] = (
        f"HOSTNAME={OLD_ID[:12]}" in env_of([f"HOSTNAME={OLD_ID[:12]}"],
                                           "elsewhere"))

    # 12. Docksentry shares another container's network (a VPN
    #     container): Docker mounts the OWNER's /etc/hostname, so
    #     mountinfo names the owner. The owner has a chosen hostname, or
    #     the default one; either way I am the joiner.
    VPN_ID = "7a" * 32
    for label, vpn_host, mode in (
            ("owner hostname chosen, joined by id", "vpnhost",
             "container:" + VPN_ID),
            ("owner hostname chosen, joined by name", "vpnhost",
             "container:vpn"),
            ("owner hostname is its short id", VPN_ID[:12],
             "container:" + VPN_ID[:12])):
        vpn = ins("vpn", VPN_ID, hostname=vpn_host)
        me = ins("ds", NEW_ID)
        me["HostConfig"]["NetworkMode"] = mode
        d = Daemon(vpn, me)
        with World(d, mount=VPN_ID, etc_hostname=vpn_host,
                   env_host=NEW_ID[:12], real_host=NEW_ID[:12]):
            c = checker_for(d)
            got = UpdateChecker.resolve_own_id()
            name = c._own_container_name()
            kill_me = c._would_kill_self("ds")
            kill_vpn = c._would_kill_self("vpn")
        checks[f"shared network, {label}: I am ds"] = (
            got == NEW_ID and name == "ds")
        checks[f"shared network, {label}: the guard refuses ds, not vpn"] = (
            kill_me is True and kill_vpn is False)
    # The owner itself (a Docksentry that others join) and an ordinary
    # container: the mountinfo id is taken, with no extra question.
    me = ins("ds", NEW_ID, hostname="mine")
    other = ins("app", "8b" * 32)
    other["HostConfig"]["NetworkMode"] = "container:ds"
    d = Daemon(me, other)
    with World(d, mount=NEW_ID, etc_hostname="mine", real_host="mine"):
        got = UpdateChecker.resolve_own_id()
    checks["owner of a shared network: I am the mountinfo id"] = (
        got == NEW_ID and not [a for a in d.calls if a[0] == "ps"])
    # A hostname the daemon does not agree with and nobody joined (QNAP):
    # the mountinfo id still counts.
    me = ins("ds", NEW_ID, hostname="qnap-name")
    d = Daemon(me, ins("app", "8b" * 32))
    with World(d, mount=NEW_ID, real_host="elsewhere"):
        got = UpdateChecker.resolve_own_id()
    checks["hostname differs, nobody joined: the mountinfo id counts"] = (
        got == NEW_ID)

    # 13. One stalled question must not blind me for good: the scan
    #     finds several with my hostname (host network), but the first
    #     call was a timeout, so the next one asks again.
    ds = ins("ds", NEW_ID, hostname="box")
    reg = ins("reg", "9c" * 32, hostname="box")
    d = Stalled(1, ds, reg)
    real_mono = time.monotonic
    clock = [0.0]
    time.monotonic = lambda: real_mono() + clock[0]
    try:
        with World(d, mount=NEW_ID, real_host="box"):
            c = checker_for(d)
            first, _ = quiet(c._own_container_name)
            blind = c._would_kill_self("ds")
            clock[0] = 3600
            later, _ = quiet(c._own_container_name)
            guard = c._would_kill_self("ds")
    finally:
        time.monotonic = real_mono
    checks["ambiguous after a stalled question: not kept for good"] = (
        first == "" and blind is False and later == "ds" and guard is True)

    # 14. A clear "no such container" is an answer and is kept: a daemon
    #     without me (a remote host) is not asked again every pass.
    d = Daemon(ins("app", "8b" * 32, hostname="app"))
    clock = [0.0]
    time.monotonic = lambda: real_mono() + clock[0]
    try:
        with World(d, mount=NEW_ID, real_host="zz"):
            c = checker_for(d)
            c._own_container_name()
            n1 = len(d.calls)
            for hours in (1, 2, 3):
                clock[0] = hours * 3600
                c._own_container_name()
                c._own_container_id()
    finally:
        time.monotonic = real_mono
    checks["a clear 'no such container' is not asked again"] = (
        len(d.calls) == n1)

    for k, v in checks.items():
        print(("  ✅" if v else "  ❌"), k)
    bad = [k for k, v in checks.items() if not v]
    for k in bad:
        print("FAIL:", k)
    print("PASS" if not bad else "FAIL")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
