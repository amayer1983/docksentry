#!/usr/bin/env python3
"""The /check hint "a newer Docksentry exists" compares what RUNS (C10).

`has_selfupdate_available` asked by tag: after a pull that was held back
(MIN_IMAGE_AGE_DAYS) or an image a rollback left out, the tag already
names the new image, its RepoDigests equal the registry's, and /check
said nothing was new for good. It now compares against the running image.

Measured (Docker 29 in a throwaway dind, containerd image store): once the
tag has moved, the old image's own RepoDigests are `[]`. So there the
digests cannot say anything about what runs, and the answer falls back to
the tag, plus one thing that needs no digest: the tag names another image
than the one that runs, and that one is not older than the running
version. Classic stores that keep the digests are asked the plain way.
"""
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import selfupdate  # noqa: E402
import version as _version  # noqa: E402
from update_checker import UpdateChecker  # noqa: E402

checks = {}
RUN, NEW = "sha256:" + "01" * 32, "sha256:" + "ab" * 32
IMAGE = "ghcr.io/amayer1983/docksentry:latest"


class Backend:
    """digests: {ref: [repo@sha256...] or None (no answer)}; ids: {tag: id}."""

    def __init__(self, digests, tag_id):
        self.digests, self.tag_id = digests, tag_id

    def run(self, args, timeout=None, **kw):
        a = list(args)
        ref = a[-1]
        if a[:1] == ["inspect"] and "RepoDigests" in a[2]:
            d = self.digests.get(ref)
            if d is None:
                return types.SimpleNamespace(returncode=1, stdout="",
                                             stderr="no such")
            import json
            return types.SimpleNamespace(returncode=0, stdout=json.dumps(d),
                                         stderr="")
        if a[:2] == ["image", "inspect"] and "{{.Id}}" in a[3]:
            if self.tag_id is None:
                return types.SimpleNamespace(returncode=1, stdout="",
                                             stderr="no such")
            return types.SimpleNamespace(returncode=0,
                                         stdout=self.tag_id + "\n", stderr="")
        return types.SimpleNamespace(returncode=1, stdout="", stderr="")


def hint(digests, tag_id, remote, label="3.0.0", running_version="3.0.0-beta.2",
         image=IMAGE, running=RUN):
    o = UpdateChecker(types.SimpleNamespace(debug=False),
                      backend=Backend(digests, tag_id))
    o.inspect_self = lambda: {"Image": running, "Config": {"Image": image}}
    o._get_remote_digest = lambda *a, **k: remote
    saved = (UpdateChecker.__dict__["image_version_label"], _version.VERSION)
    UpdateChecker.image_version_label = staticmethod(lambda i: label)
    _version.VERSION = running_version
    try:
        return o.has_selfupdate_available()
    except Exception as e:                                   # noqa: BLE001
        print(f"      → {type(e).__name__}: {e}")
        return None
    finally:
        UpdateChecker.image_version_label, _version.VERSION = saved


D_OLD, D_NEW = "sha256:" + "d1" * 32, "sha256:" + "d2" * 32
repo = "ghcr.io/amayer1983/docksentry@"

# Classic store: the running image keeps its digest, the tag was pulled
# (held back) and already holds the registry's image.
checks["a held pull (classic store): the running digest is not the "
       "registry's, the hint stays"] = hint(
    {RUN: [repo + D_OLD], IMAGE: [repo + D_NEW]}, NEW, D_NEW) is True
checks["…and when the running image IS the registry's, no hint"] = hint(
    {RUN: [repo + D_NEW], IMAGE: [repo + D_NEW]}, RUN, D_NEW) is False
checks["…classic store, the tag holds an OLDER version than the running "
       "one: no hint (the press would refuse it), as on containerd"] = (
    hint({RUN: [repo + D_OLD], IMAGE: [repo + D_NEW]}, NEW, D_NEW,
         label="2.19.4") is False)
checks["…classic store, the tag holds an image without a version label: "
       "the hint stays"] = hint(
    {RUN: [repo + D_OLD], IMAGE: [repo + D_NEW]}, NEW, D_NEW,
    label="") is True
# containerd store: the old image has no digests once the tag moved.
checks["a held pull (containerd store: no digests of the running image): "
       "the tag names another, newer image, the hint stays"] = hint(
    {RUN: [], IMAGE: [repo + D_NEW]}, NEW, D_NEW) is True
checks["…the tag holds an OLDER version than the running one: no hint"] = (
    hint({RUN: [], IMAGE: [repo + D_NEW]}, NEW, D_NEW,
         label="2.19.4") is False)
checks["…the tag holds an image without a version label: the hint stays"] = (
    hint({RUN: [], IMAGE: [repo + D_NEW]}, NEW, D_NEW, label="") is True)
checks["…the tag's id cannot be read: it falls back to the tag's digests"] = (
    hint({RUN: [], IMAGE: [repo + D_NEW]}, None, D_NEW) is False)
checks["…and a registry that has moved on since says there is more"] = (
    hint({RUN: [], IMAGE: [repo + D_OLD]}, None, D_NEW) is True)
# The plain cases, as before.
checks["the tag is the running image, the registry is ahead: hint"] = hint(
    {RUN: [repo + D_OLD], IMAGE: [repo + D_OLD]}, RUN, D_NEW) is True
checks["the tag is the running image, the registry agrees: no hint"] = hint(
    {RUN: [repo + D_NEW], IMAGE: [repo + D_NEW]}, RUN, D_NEW) is False
checks["…ids in the two forms (bare hex from Podman) are the same image"] = (
    hint({RUN: [], IMAGE: [repo + D_NEW]}, RUN[len("sha256:"):],
         D_NEW) is False)
_BARE = RUN[len("sha256:"):]
checks["…the running id bare (Podman) and the tag's id with its prefix: "
       "the same image, no hint"] = hint(
    {_BARE: [], IMAGE: [repo + D_NEW]}, RUN, D_NEW, running=_BARE) is False
checks["no digests anywhere (a locally built image): no hint"] = hint(
    {RUN: [], IMAGE: []}, RUN, D_NEW) is False
checks["the registry gives no digest: no hint"] = hint(
    {RUN: [repo + D_OLD], IMAGE: [repo + D_OLD]}, NEW, None) is False
checks["a digest-pinned image can not be asked: no hint"] = hint(
    {RUN: [repo + D_OLD]}, NEW, D_NEW,
    image="ghcr.io/amayer1983/docksentry@sha256:" + "ab" * 32) is False
checks["a daemon that does not answer: no hint, no crash"] = hint(
    {RUN: None, IMAGE: None}, None, D_NEW) is False

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
for k in bad:
    print(f"  FAIL  {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
