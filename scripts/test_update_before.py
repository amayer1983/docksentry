#!/usr/bin/env python3
""""Before" on an update line is the image the container ran (UX7).

From my live test on 22.11.2026: `ds-test-a` and `ds-test-b` both run
`traefik/whoami:latest`. The batch updated `ds-test-b` first, its pull
moved the tag — and the line for `ds-test-a` then read
"2026-07-29 → 2026-07-29" without "v1.10.1 → v1.12.0". The date and the
version from before the pull were read from the *tag*, and the tag
already pointed at the new image.

Measured on this machine before writing this (rootless podman 4.9.3, a
throwaway tag and two created containers): after retagging, `image
inspect <tag>` returned the new image's ID and date, while `inspect
--format {{.Image}} <container>` still returned the old ID, and `image
inspect <that ID>` the old date. Docker answers `inspect --format
{{.Image}}` with a `sha256:` ID that `image inspect` takes as it is
(read on `ds-test-a`, nothing changed).

So "before" comes from the image the container runs, read before the
pull; the tag stays the fallback when that ID can't be read.

Driven, not searched for: the real `_update_standalone` and
`_update_compose`, the real image readers (`_get_image_created`,
`_get_image_version_label`, `_get_image_size`), against a Docker stand-in
that keeps tags, images and containers apart the way the daemon does.
"""

import os
import shutil
import sys
import tempfile
import types

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "app"))

from update_checker import UpdateChecker  # noqa: E402

try:
    from update_result import Change  # noqa: E402
except ImportError:                     # before K3
    Change = None

checks = {}
TAG = "traefik/whoami:latest"
OLD, NEW = "sha256:" + "a" * 64, "sha256:" + "b" * 64
IMAGES = {OLD: ("2026-07-29", "1.10.1"), NEW: ("2026-11-20", "1.12.0")}


class Docker:
    """Tags, images and containers, kept apart like the daemon keeps them.

    A pull moves the tag; a container keeps the image ID it was created
    from until it is recreated."""

    name = "local"

    def __init__(self, can_read_id=True, old_image_there=True):
        self.tags = {TAG: OLD}
        self.containers = {"ds-test-a": OLD, "ds-test-b": OLD}
        self.can_read_id = can_read_id
        self.old_image_there = old_image_there
        self.calls = []

    def _ok(self, out="", rc=0):
        return types.SimpleNamespace(returncode=rc, stdout=out, stderr="")

    def _image(self, ref):
        ref = self.tags.get(ref, ref)
        if ref == OLD and not self.old_image_there:
            return None, None
        return ref, IMAGES.get(ref)

    def run(self, args, timeout=None):
        self.calls.append(list(args))
        if args[:2] == ["image", "inspect"] and "--format" in args:
            fmt = args[args.index("--format") + 1]
            iid, meta = self._image(args[-1])
            if meta is None:
                return self._ok(rc=1)
            created, version = meta
            out = (fmt.replace("{{.Created}}", f"{created}T10:00:00Z")
                      .replace("{{.Size}}", "20971520")
                      .replace("{{.Id}}", iid)
                      .replace('{{index .Config.Labels '
                               '"org.opencontainers.image.version"}}',
                               version))
            return self._ok(out)
        if args[:3] == ["inspect", "--format", "{{.Image}}"]:
            if not self.can_read_id:
                return self._ok(rc=1)
            return self._ok(self.containers.get(args[3], ""))
        if args[:1] == ["inspect"]:
            name = args[-1]
            return self._ok(
                '[{"Name": "/%s", "Image": "%s", "Config": {"Image": "%s",'
                ' "Env": [], "Labels": {}}, "HostConfig": {"RestartPolicy":'
                ' {"Name": "no"}, "Binds": [], "PortBindings": {}},'
                ' "Mounts": []}]' % (name, self.containers.get(name, ""),
                                     TAG))
        if args[:1] == ["compose"] and "pull" in args:
            self.tags[TAG] = NEW
        return self._ok()

    def pull(self, image, timeout=None):
        self.calls.append(["pull", image])
        self.tags[image] = NEW
        return self._ok()

    def __getattr__(self, verb):
        if verb.startswith("_"):
            raise AttributeError(verb)
        return lambda *a, **kw: self._ok()


def _checker(docker):
    history = []
    c = UpdateChecker.__new__(UpdateChecker)
    c.config = types.SimpleNamespace(docker_stop_timeout=10, language="en",
                                     container_cli="docker", debug=False)
    c._backend = docker
    for fn in ("_debug", "_trace", "_clear_inflight"):
        setattr(c, fn, lambda *a, **kw: None)
    c._save_history = lambda n, i, ok, detail: history.append((n, detail))
    c._lifecycle_timeout = lambda: 30
    c._container_exists = lambda n: True
    c._rename_container = lambda src, dst: True
    c._stop_container = lambda n, inspect_config=None: (True, "")
    c._get_image_defaults = lambda img: {}
    c._image_config = lambda img: {}
    c._cgroup_version = lambda backend: 2
    c._build_run_args = lambda *a, **kw: ["docker", "run", "-d", "x"]
    c._attach_extra_networks = lambda *a, **kw: None
    c._layer_farewell = lambda n: ""
    c._tail_logs = lambda n, lines=10: ""
    c._health_output = lambda n: ""
    c._verify_running_image = lambda n, i: (True, "")
    c._wait_healthy = lambda name, **kw: ("healthy", "running", "")
    return c, history


_tmp = tempfile.mkdtemp(prefix="ux7-compose-")
_yml = os.path.join(_tmp, "compose.yml")
with open(_yml, "w", encoding="utf-8") as fh:
    fh.write("services: {}\n")


def _standalone(c, name):
    return c._update_standalone(name, TAG)


def _compose(c, name):
    c._compose_files = lambda cf, wd: [_yml]
    return c._update_compose(name, TAG, "stack", name, _yml, _tmp)


def _batch(drive, **kw):
    """Update ds-test-b, then ds-test-a — both on the same tag, the way
    the batch in my live test ran them. Returns the two (ok, msg)."""
    docker = Docker(**kw)
    c, history = _checker(docker)
    out = []
    for name in ("ds-test-b", "ds-test-a"):
        try:
            ok, msg = drive(c, name)
        except Exception as e:                            # noqa: BLE001
            ok, msg = None, f"{type(e).__name__}: {e}"
        out.append((ok, msg))
        if ok:
            # The recreate put this container on what the tag names now.
            docker.containers[name] = docker.tags[TAG]
    return out, history, docker


ARROW = "🗓️ 2026-07-29 → 2026-11-20, 📦 20 MB (v1.10.1 → v1.12.0)"
try:
    for what, drive in (("standalone", _standalone), ("compose", _compose)):
        (b, a), history, docker = _batch(drive)
        checks[f"{what}: the first container on a shared tag gets old → "
               f"new"] = b[0] is True and ARROW in b[1]
        checks[f"{what}: the second one too — its before is its own image, "
               f"not the tag the first pull moved"] = (
            a[0] is True and ARROW in a[1])
        checks[f"…({what}) no \"new build\" and no date twice for it"] = (
            a[0] is True and "new build" not in a[1]
            and "2026-11-20 → 2026-11-20" not in a[1])
        # The same numbers as data, for a channel that wants them rather
        # than the sentence (K3).
        checks[f"…({what}) its message carries them as data"] = (
            Change is not None and getattr(a[1], "change", None) == Change(
                "2026-07-29", "2026-11-20", "20 MB", "1.10.1", "1.12.0"))
        checks[f"…({what}) its history entry says the same"] = (
            [d for n, d in history if n == "ds-test-a"] != []
            and all(ARROW in d for n, d in history if n == "ds-test-a"))
        _first_read = [i for i, x in enumerate(docker.calls)
                       if x[:3] == ["inspect", "--format", "{{.Image}}"]
                       and x[3] == "ds-test-a"]
        _its_pull = [i for i, x in enumerate(docker.calls)
                     if i > (_first_read[0] if _first_read else 10 ** 9)
                     and (x[0] == "pull" or (x[0] == "compose"
                                             and "pull" in x))]
        checks[f"…({what}) the container's image is read before its "
               f"pull"] = bool(_first_read) and bool(_its_pull)
        if not checks[f"{what}: the second one too — its before is its own "
                      f"image, not the tag the first pull moved"]:
            print(f"      → {what}: {a[0]!r} {a[1][:160]!r}")

        # The tag is the fallback: an ID that can't be read, or an image
        # that is gone, gives the line it gave before — not a crash, not
        # "?" where the tag still knows.
        (b, a), history, _ = _batch(drive, can_read_id=False)
        checks[f"…({what}) container's image unreadable: the tag, as "
               f"before"] = (
            b[0] is True and ARROW in b[1] and a[0] is True
            and "📦 20 MB" in a[1] and "?" not in a[1].split("📦")[0])
        (b, a), history, _ = _batch(drive, old_image_there=False)
        checks[f"…({what}) container's image gone: the tag, as before"] = (
            b[0] is True and a[0] is True and "📦 20 MB" in a[1]
            and "?" not in a[1].split("📦")[0])
finally:
    shutil.rmtree(_tmp, ignore_errors=True)

# One container on its own tag: nothing changes for it.
docker = Docker()
c, history = _checker(docker)
ok, msg = _standalone(c, "ds-test-a")
checks["one container on its own: old → new with the version, as before"] = (
    ok is True and ARROW in msg)

# The old date is the container's image even when the tag names
# something else entirely — measured as the podman retag above.
docker = Docker()
docker.tags[TAG] = NEW
c, history = _checker(docker)
ok, msg = _standalone(c, "ds-test-a")
checks["tag already moved before this update started: before is still "
       "2026-07-29"] = ok is True and ARROW in msg

# The numbers ride along as data on every message that measured them, not
# only on a plain OK (K3): a slow start (standalone and compose) and a
# `--rm` container recreated after it vanished on stop, healthy or not.
CHANGE = (Change("2026-07-29", "2026-11-20", "20 MB", "1.10.1", "1.12.0")
          if Change is not None else object())


def _carries(ok, msg, want_ok):
    return ok is want_ok and getattr(msg, "change", None) == CHANGE


os.makedirs(_tmp, exist_ok=True)       # the compose path needs its file
with open(_yml, "w", encoding="utf-8") as fh:
    fh.write("services: {}\n")
try:
    # Each path's own words, so a fallback to the other path can't pass.
    for what, drive, words in (("standalone", _standalone, "left running"),
                               ("compose", _compose, "left in place")):
        try:
            c, _ = _checker(Docker())
            c._wait_healthy = lambda name, **kw: ("starting", "running",
                                                   "starting")
            ok, msg = drive(c, "ds-test-a")
            good = (_carries(ok, msg, True) and "still 'starting'" in msg
                    and words in msg)
        except Exception as e:                            # noqa: BLE001
            good, msg = False, f"{type(e).__name__}: {e}"
        checks[f"…({what}) a slow start's message carries them as "
               f"data"] = good
        if not good:
            print(f"      → {what} slow start: {str(msg)[:160]!r}")
finally:
    shutil.rmtree(_tmp, ignore_errors=True)

for outcome, want_ok, words in (("healthy", True, "recreated after "
                                 "auto-remove"),
                                ("unhealthy", False, "Recreated after "
                                 "auto-remove")):
    try:
        c, _ = _checker(Docker())
        c._container_exists = lambda n: False
        c._wait_healthy = lambda name, o=outcome, **kw: (o, "running", o)
        ok, msg = _standalone(c, "ds-test-a")
        good = _carries(ok, msg, want_ok) and words in msg
    except Exception as e:                                # noqa: BLE001
        good, msg = False, f"{type(e).__name__}: {e}"
    checks[f"…a --rm container recreated after auto-remove ({outcome}): "
           f"its message carries them as data"] = good
    if not good:
        print(f"      → --rm {outcome}: {str(msg)[:160]!r}")

# ── verdict ────────────────────────────────────────────────────────────
print("UX7 — before on an update line is the image the container ran")
failed = 0
for name, ok in checks.items():
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    failed += not ok
print(f"{len(checks) - failed}/{len(checks)} passed")
sys.exit(1 if failed else 0)
