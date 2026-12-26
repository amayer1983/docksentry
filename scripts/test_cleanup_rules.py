#!/usr/bin/env python3
"""What cleanup is allowed to delete, and what it must keep.

A suite-wide mutation sweep on 11.10.2026 found four promises here that
nothing held — the enforcement could be deleted and none of 201
procedures went red. Three of them delete data, which is the one class
of defect a user cannot undo:

* **`CLEANUP_BACKUP_DAYS`** — drop the `getmtime(path) < cutoff` and
  `_prune_old_backups` deletes *every* tarball it finds. Those tarballs
  exist precisely because the image is gone; they are the only copy.
* **`CLEANUP_GRACE_HOURS`** — drop the `until=` and `docker image prune
  --all --force` is an unfiltered prune of everything unused. The grace
  period is the whole difference between "tidy up what has been idle for
  a day" and "delete the image you built this morning".
* **`CLEANUP_BACKUP_LOCAL_ONLY`** — switch the branch off and the
  locally-built image is pruned with no copy taken. `_backup_local_unused_images`
  was called from no procedure at all.

The fourth is the counter-direction and it matters as much: a prune that
refuses to delete anything fills the disk, which is how a host stops
updating. So each rule is checked in both directions.

Driven, not grepped. A real temp directory with real directories at real
mtimes for the retention half, and a backend stand-in that records the
**keyword** arguments for the prune half. That last point is not
incidental: the fixture in `test_cleanup_shared.py` is
`def image_prune(self, **kw)`, which swallows every kwarg — so `until=`
was passed to something that could not notice it was missing. A stand-in
replaces the environment (the daemon), never the decision, and here the
decision is which flags the call carries.
"""

import json
import os
import sys
import tempfile
import time
import subprocess
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from update_checker import UpdateChecker  # noqa: E402

checks = {}


class _Backend:
    """A daemon that answers, and remembers exactly how it was asked."""

    def __init__(self, images=None, used=None, inspect=None, save_ok=True,
                 dangling=None):
        #: `CreatedAt` lines, as `docker images --filter dangling=true`
        #: prints them — what the cleanup preview counts.
        self._dangling = dangling or []
        self.prunes = []
        self.saves = []
        #: Every daemon call that changes something, in the order it
        #: arrived. Counting the two separately said nothing about
        #: which came first, and first is the whole point.
        self.order = []
        self._images = images or []
        self._used = used or []
        self._inspect = inspect or {}
        self._save_ok = save_ok

    def image_prune(self, all=False, force=False, until=None, timeout=None):
        # Named parameters, not `**kw`: a signature that swallows
        # everything cannot tell a missing `until` from a present one,
        # and that is the hole this procedure exists to close.
        self.prunes.append({"all": all, "force": force, "until": until})
        self.order.append("prune")
        return types.SimpleNamespace(
            returncode=0, stdout="Total reclaimed space: 0B", stderr="")

    def image_save(self, img_id, path, timeout=None):
        self.saves.append((img_id, path))
        self.order.append("save")
        if self._save_ok:
            with open(path, "wb") as f:
                f.write(b"tarball")
        return types.SimpleNamespace(
            returncode=0 if self._save_ok else 1, stdout="",
            stderr="" if self._save_ok else "no space left")

    def run(self, args, timeout=None):
        if args[:2] == ["ps", "-a"]:
            out = "\n".join(self._used)
        elif args[:2] == ["image", "ls"]:
            out = "\n".join(self._images)
        elif args[:1] == ["images"]:
            out = "\n".join(self._dangling)
        elif args[:2] == ["image", "inspect"]:
            meta = self._inspect.get(args[2])
            if meta is None:
                return types.SimpleNamespace(returncode=1, stdout="", stderr="")
            out = json.dumps([meta])
        else:
            out = ""
        return types.SimpleNamespace(returncode=0, stdout=out, stderr="")


def _checker(backend, **cfg):
    d = tempfile.mkdtemp(prefix="cleanup-")
    base = dict(data_dir=d, cleanup_grace_hours=24, cleanup_backup_days=7,
                cleanup_backup_local_only=False,
                cleanup_backup_dir=os.path.join(d, "backups"),
                language="en", debug=False)
    base.update(cfg)
    c = UpdateChecker.__new__(UpdateChecker)
    c.config = types.SimpleNamespace(**base)
    c._backend = backend
    # `backend` is a read-only property that falls back to `_backend`.
    c._debug = lambda *a, **kw: None
    c._t = lambda key, **kw: key
    return c


# ── the grace period reaches the daemon ──────────────────────────────
# `docs/configuration.md` documents `CLEANUP_GRACE_HOURS`. Without the
# `until=` the call is `image prune --all --force`, which deletes every
# unused image including the one built an hour ago.
_b = _Backend()
_checker(_b, cleanup_grace_hours=24).cleanup_images()
checks["the prune carries a grace period"] = (
    len(_b.prunes) == 1 and _b.prunes[0]["until"] == "24h")

_b = _Backend()
_checker(_b, cleanup_grace_hours=72).cleanup_images()
checks["…the one that was configured, not a fixed one"] = (
    bool(_b.prunes) and _b.prunes[0]["until"] == "72h")

_b = _Backend()
_checker(_b, cleanup_grace_hours="nonsense").cleanup_images()
checks["…and an unreadable setting falls back to a day"] = (
    bool(_b.prunes) and _b.prunes[0]["until"] == "24h")

# …and it really is a prune, or the two checks above pass on a call that
# deletes nothing.
checks["…while still being an actual prune"] = (
    bool(_b.prunes) and _b.prunes[0]["all"] and _b.prunes[0]["force"])

# Zero is a value, not an absence. The Settings form accepts it
# (`config.INT_RANGES` gives 0–8760) and docs/configuration.md says "0 means no
# grace at all" — but both call sites read `int(value or 24)`, and 0
# is falsy, so the single setting that switches the grace off became
# the default instead (audit, 07.11.2026).
_b = _Backend()
_checker(_b, cleanup_grace_hours=0).cleanup_images()
checks["…and a grace of zero really means none"] = (
    bool(_b.prunes) and _b.prunes[0]["until"] == "0h")

# ── the preview that answers "why did cleanup free nothing?" ────────
# `grace_holds_back` is what tells the owner, before running anything,
# that all thirty-three unused images are younger than the grace (#63).
# Nothing drove it: setting the grace to 999 inside it changed no
# procedure's result (audit, 07.11.2026).
_AGED = None


def _ago(hours):
    from datetime import datetime, timedelta, timezone
    t = datetime.now(timezone.utc) - timedelta(hours=hours)
    return t.strftime("%Y-%m-%d %H:%M:%S %z")


_AGED = [_ago(1), _ago(5), _ago(100), _ago(200)]

_p, _h, _g = _checker(_Backend(dangling=_AGED),
                      cleanup_grace_hours=24).grace_holds_back()
checks["the preview counts what the grace holds back"] = (_h == 2)
checks["…and what a cleanup would take right now"] = (_p == 2)
checks["…and reports the grace it used"] = (_g == 24)

# Both counter-directions, because a function returning a constant
# would satisfy the three above.
_p, _h, _g = _checker(_Backend(dangling=_AGED),
                      cleanup_grace_hours=0).grace_holds_back()
checks["…with no grace, nothing is held back"] = (_h == 0 and _p == 4)
checks["…and zero is reported as zero, not as the default"] = (_g == 0)

_p, _h, _g = _checker(_Backend(dangling=_AGED),
                      cleanup_grace_hours=8760).grace_holds_back()
checks["…while a long grace holds every one of them"] = (_h == 4 and _p == 0)

# ── retention deletes the old and keeps the young ────────────────────
# Both halves, because they fail in opposite and equally bad ways: no
# cutoff deletes the only copy of a locally-built image, and a cutoff
# that never fires fills the disk the feature exists to protect.
def _retention(days, ages_in_days):
    """Lay out backup dirs at given ages; which survive the prune?"""
    c = _checker(_Backend(), cleanup_backup_days=days)
    root = c.config.cleanup_backup_dir
    os.makedirs(root, exist_ok=True)
    now = time.time()
    for age in ages_in_days:
        p = os.path.join(root, f"age-{age}")
        os.makedirs(p, exist_ok=True)
        with open(os.path.join(p, "image.tar"), "wb") as f:
            f.write(b"x")
        os.utime(p, (now - age * 86400, now - age * 86400))
    c._prune_old_backups()
    return sorted(os.listdir(root))


checks["a backup older than the window is deleted"] = (
    _retention(7, [30]) == [])
checks["…and one inside it is kept"] = (
    _retention(7, [1]) == ["age-1"])
checks["…with the boundary read from the setting"] = (
    _retention(30, [10, 60]) == ["age-10"])
# Zero is not "delete everything": `int(cfg or 7)` reads it as unset
# and falls back to a week. Worth pinning rather than discovering —
# somebody setting `CLEANUP_BACKUP_DAYS=0` to mean "keep nothing" gets
# the default instead, and the behaviour should at least be the safe
# one of the two.
checks["a retention of zero falls back to the default, not to purge"] = (
    _retention(0, [1, 30]) == ["age-1"])
checks["an unreadable retention setting falls back to a week"] = (
    _retention("nonsense", [3, 30]) == ["age-3"])
# A missing directory is not an error — cleanup runs before the first
# backup exists. Asserted on what comes out, not on "it did not throw":
# the prune returns without creating anything, so the directory is still
# absent afterwards.
_c = _checker(_Backend())
_c._prune_old_backups()
checks["cleanup before the first backup leaves nothing behind"] = (
    not os.path.exists(_c.config.cleanup_backup_dir))

# ── the local-image copy, and when it is taken ───────────────────────
# A locally-built image has no registry to come back from. `docker pull`
# cannot recreate it, so the tarball is the only copy there will ever be.
LOCAL = {"RepoDigests": [], "RepoTags": ["myapp:1.0"]}
REGISTRY = {"RepoDigests": ["nginx@sha256:abc"], "RepoTags": ["nginx:1.25"]}
DANGLING = {"RepoDigests": [], "RepoTags": []}

_b = _Backend(images=["sha256:local"], used=[],
              inspect={"sha256:local": LOCAL})
_saved = _checker(_b, cleanup_backup_local_only=True
                  )._backup_local_unused_images()
checks["an unused locally-built image is saved first"] = (
    len(_saved) == 1 and _b.saves and _b.saves[0][0] == "sha256:local")
checks["…to a file that exists afterwards"] = (
    bool(_saved) and os.path.isfile(_saved[0][1]))

# The three it must NOT copy, each for its own reason — without these
# the check above passes on a step that tarballs the whole image store.
_b = _Backend(images=["sha256:reg"], used=[],
              inspect={"sha256:reg": REGISTRY})
checks["an image that lives in a registry is not copied"] = (
    _checker(_b, cleanup_backup_local_only=True
             )._backup_local_unused_images() == [] and _b.saves == [])

_b = _Backend(images=["sha256:dang"], used=[],
              inspect={"sha256:dang": DANGLING})
checks["…nor a dangling build leftover"] = (
    _checker(_b, cleanup_backup_local_only=True
             )._backup_local_unused_images() == [] and _b.saves == [])

_b = _Backend(images=["sha256:local"], used=["sha256:local"],
              inspect={"sha256:local": LOCAL})
checks["…nor one a container is still using"] = (
    _checker(_b, cleanup_backup_local_only=True
             )._backup_local_unused_images() == [] and _b.saves == [])

# And the switch: with the setting off nothing is copied, with it on the
# copy happens before the prune that would delete the image.
_b = _Backend(images=["sha256:local"], used=[],
              inspect={"sha256:local": LOCAL})
_checker(_b, cleanup_backup_local_only=False).cleanup_images()
checks["with the setting off no copy is taken"] = (
    _b.saves == [] and len(_b.prunes) == 1)

# …and the ORDER, which is the file's whole argument and which
# `len(saves)==1 and len(prunes)==1` did not hold: an audit moved the
# backup step to after `image_prune` and this stayed green. The
# tarball exists because the image is gone, so a copy taken afterwards
# is a copy of nothing.
_b = _Backend(images=["sha256:local"], used=[],
              inspect={"sha256:local": LOCAL})
_checker(_b, cleanup_backup_local_only=True).cleanup_images()
checks["…and with it on, a copy is taken and the prune runs"] = (
    len(_b.saves) == 1 and len(_b.prunes) == 1)
checks["…with the copy BEFORE the prune, not after it"] = (
    _b.order[:2] == ["save", "prune"])
if _b.order[:2] != ["save", "prune"]:
    print(f"      → order was {_b.order}")

# A failed save must not be reported as a copy taken — the whole value
# of the step is that the tarball is there when the image is gone.
_b = _Backend(images=["sha256:local"], used=[],
              inspect={"sha256:local": LOCAL}, save_ok=False)
checks["a save that failed is not counted as a backup"] = (
    _checker(_b, cleanup_backup_local_only=True
             )._backup_local_unused_images() == [])

# …and a backup step that throws must not stop the prune: the disk is
# what cleanup is protecting.
class _Exploding(_Backend):
    def run(self, args, timeout=None):
        if args[:2] == ["ps", "-a"]:
            raise RuntimeError("daemon went away")
        return super().run(args, timeout)


_b = _Exploding()
_checker(_b, cleanup_backup_local_only=True).cleanup_images()
checks["a failed backup step does not cancel the prune"] = (
    len(_b.prunes) == 1)

# ── an image whose copy could not be written stays ───────────────────
# `image prune -a` cannot leave one image out. So when a copy failed the
# prune goes without `-a`: untagged leftovers only, and every image the
# backup step copies carries a tag. That a prune without `-a` keeps a
# tagged unused image and removes an untagged one I measured against a
# real daemon (Docker 29.10.2, throwaway dind); here it is the call that
# is read, and the answer.
import i18n  # noqa: E402

_EN = i18n.get_translator("en")


def _cleanup(backend, **cfg):
    c = _checker(backend, cleanup_backup_local_only=True, **cfg)
    c._t = _EN
    ok, msg = c.cleanup_images()
    return c, ok, msg


def _warning(c, error):
    return _EN("cleanup_backup_failed", dir=c.config.cleanup_backup_dir,
               error=error)


_b = _Backend(images=["sha256:local"], used=[],
              inspect={"sha256:local": LOCAL}, save_ok=False)
_c, _ok, _msg = _cleanup(_b)
checks["the sentence for a backup that failed exists"] = (
    _warning(_c, "x") != "cleanup_backup_failed"
    and "{" not in _warning(_c, "x"))
checks["a copy that could not be written: the prune leaves tagged images "
       "alone (no `all`)"] = (
    len(_b.prunes) == 1 and _b.prunes[0]["all"] is False)
checks["…still forced and still behind the grace period"] = (
    len(_b.prunes) == 1 and _b.prunes[0]["force"] is True
    and _b.prunes[0]["until"] == "24h")
checks["…the copy was tried before the prune"] = (
    _b.order[:2] == ["save", "prune"])
checks["…and the answer says so, with the folder and the daemon's words"] = (
    _ok is True and _msg.endswith("\n" + _warning(_c, "no space left"))
    and _c.config.cleanup_backup_dir in _msg)
checks["…and does not call it a backup taken"] = (
    _EN("cleanup_backed_up", count=1, dir=_c.config.cleanup_backup_dir)
    not in _msg)
if not checks["…and the answer says so, with the folder and the daemon's "
              "words"]:
    print(f"      → {_msg!r}")

# One copy written, one not: still without `all` (the prune cannot tell
# them apart), the written one is counted, the failure is said.
class _SecondSaveFails(_Backend):
    def image_save(self, img_id, path, timeout=None):
        self._save_ok = img_id == "sha256:one"
        return super().image_save(img_id, path, timeout)


_b = _SecondSaveFails(
    images=["sha256:one", "sha256:two"], used=[],
    inspect={"sha256:one": {"RepoDigests": [], "RepoTags": ["one:1"]},
             "sha256:two": {"RepoDigests": [], "RepoTags": ["two:1"]}})
_c, _ok, _msg = _cleanup(_b)
checks["one copy of two failed: no `all`, the written copy is counted and "
       "the failure is said"] = (
    len(_b.saves) == 2 and len(_b.prunes) == 1
    and _b.prunes[0]["all"] is False
    and _EN("cleanup_backed_up", count=1,
            dir=_c.config.cleanup_backup_dir) in _msg
    and _msg.endswith("\n" + _warning(_c, "no space left")))

# The folder cannot be made (a file sits where it should be): no copy
# can be written at all. The same: no `all`, and the answer says it.
_b = _Backend(images=["sha256:local"], used=[],
              inspect={"sha256:local": LOCAL})
_blocked = os.path.join(tempfile.mkdtemp(prefix="cleanup-"), "backups")
with open(_blocked, "w") as _f:
    _f.write("not a folder")
_c, _ok, _msg = _cleanup(_b, cleanup_backup_dir=_blocked)
checks["a backup folder that cannot be made: no copy, the prune leaves "
       "tagged images alone, the answer says so"] = (
    _b.saves == [] and len(_b.prunes) == 1 and _b.prunes[0]["all"] is False
    and _b.prunes[0]["until"] == "24h" and _ok is True
    and _EN("cleanup_backup_failed", dir=_blocked, error="File exists")
    in _msg)
if not checks["a backup folder that cannot be made: no copy, the prune "
              "leaves tagged images alone, the answer says so"]:
    print(f"      → prunes {_b.prunes}, {_msg!r}")

# A prune that freed nothing answers through another sentence; the
# failure is said there too.
class _FreedNothing(_Backend):
    def image_prune(self, **kw):
        r = super().image_prune(**kw)
        r.stdout = ""
        return r


_b = _FreedNothing(images=["sha256:local"], used=[],
                   inspect={"sha256:local": LOCAL}, save_ok=False)
_c, _ok, _msg = _cleanup(_b)
checks["a copy that could not be written and nothing freed: said there "
       "too"] = (
    _ok is True and _b.prunes[0]["all"] is False
    and _msg == _EN("cleanup_none") + "\n" + _warning(_c, "no space left"))
_b = _FreedNothing(images=["sha256:reg"], used=[],
                   inspect={"sha256:reg": REGISTRY})
_c, _ok, _msg = _cleanup(_b)
checks["…and with nothing failed that answer is the old one"] = (
    _ok is True and _msg == _EN("cleanup_none"))

# The other direction, each with its own reason for `all` to stay on:
# every copy written; nothing to copy; the setting off.
_b = _Backend(images=["sha256:local"], used=[],
              inspect={"sha256:local": LOCAL})
_c, _ok, _msg = _cleanup(_b)
checks["every copy written: the prune takes unused tagged images too "
       "(`all`), and nothing is said about a failure"] = (
    len(_b.prunes) == 1 and _b.prunes[0]["all"] is True
    and _b.prunes[0]["until"] == "24h"
    and _warning(_c, "x")[:30] not in _msg
    and _EN("cleanup_backed_up", count=1,
            dir=_c.config.cleanup_backup_dir) in _msg)

_b = _Backend(images=["sha256:reg"], used=[],
              inspect={"sha256:reg": REGISTRY})
_c, _ok, _msg = _cleanup(_b)
checks["nothing to copy: `all`, and nothing is said about a failure"] = (
    len(_b.prunes) == 1 and _b.prunes[0]["all"] is True
    and _warning(_c, "x")[:30] not in _msg)

_b = _Backend(images=["sha256:local"], used=[],
              inspect={"sha256:local": LOCAL}, save_ok=False)
_c = _checker(_b, cleanup_backup_local_only=False)
_c._t = _EN
_ok, _msg = _c.cleanup_images()
checks["the setting off: `all`, no copy tried, nothing said about a "
       "failure"] = (
    _b.saves == [] and len(_b.prunes) == 1 and _b.prunes[0]["all"] is True
    and _warning(_c, "x")[:30] not in _msg)

# Old tarballs that cannot be cleared away are not a copy that failed.
_b = _Backend(images=["sha256:local"], used=[],
              inspect={"sha256:local": LOCAL})
_c = _checker(_b, cleanup_backup_local_only=True)
_c._t = _EN


def _boom():
    raise OSError("retention went wrong")


_c._prune_old_backups = _boom
_ok, _msg = _c.cleanup_images()
checks["old backups that cannot be cleared do not count as a failed "
       "copy"] = (
    len(_b.prunes) == 1 and _b.prunes[0]["all"] is True
    and _warning(_c, "x")[:30] not in _msg)

# An image the step could not look at is not "nothing to copy": the daemon
# answered `image inspect` with an error, or with something that is not
# JSON, or `image ls`/`ps -a` failed (measured on b5ace3e: the prune ran
# with `-a` and the green total was all the answer said).
class _Odd(_Backend):
    """A daemon that answers one kind of call the way `how` says."""

    def __init__(self, what, how, **kw):
        super().__init__(**kw)
        self._what, self._how = what, how

    def run(self, args, timeout=None):
        if args[:len(self._what)] == self._what:
            if self._how == "rc1":
                return types.SimpleNamespace(
                    returncode=1, stdout="", stderr="daemon said no")
            return types.SimpleNamespace(
                returncode=0, stdout="<html>502</html>", stderr="")
        return super().run(args, timeout)


for _what, _how, _label in (
        (["image", "inspect"], "rc1", "`image inspect` fails"),
        (["image", "inspect"], "html", "`image inspect` is not JSON"),
        (["image", "ls"], "rc1", "`image ls` fails"),
        (["ps", "-a"], "rc1", "`ps -a` fails")):
    _b = _Odd(_what, _how, images=["sha256:local"], used=[],
              inspect={"sha256:local": LOCAL})
    _c, _ok, _msg = _cleanup(_b)
    checks[f"{_label}: the tagged images stay (no `all`)"] = (
        len(_b.prunes) == 1 and _b.prunes[0]["all"] is False)
    checks[f"…{_label}: and the result says the backup failed"] = (
        _warning(_c, "")[:30] in _msg)
_b = _Odd(["image", "inspect"], "rc1", images=["sha256:local"], used=[],
          inspect={"sha256:local": LOCAL})
_c, _ok, _msg = _cleanup(_b)
checks["…the daemon's own words are in the sentence"] = (
    "daemon said no" in _msg)

# A save that does not answer: the sentence names the time, not the argv.
class _SlowSave(_Backend):
    def image_save(self, img_id, path, timeout=None):
        raise subprocess.TimeoutExpired(
            ["docker", "image", "save", "-o", path, img_id], 600)


_b = _SlowSave(images=["sha256:local"], used=[],
               inspect={"sha256:local": LOCAL})
_c, _ok, _msg = _cleanup(_b)
checks["a save that times out: no `all`, and the sentence names the time "
       "and not the command"] = (
    len(_b.prunes) == 1 and _b.prunes[0]["all"] is False
    and "timeout 600 s" in _msg and "docker" not in _msg
    and "sha256" not in _msg)

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
