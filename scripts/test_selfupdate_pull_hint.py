#!/usr/bin/env python3
"""A denied pull says which of the two things it probably is.

The pull lives in the neutral `selfupdate` module since the core was
pulled out of the bots, so that is the code this drives.

`pull access denied ... repository does not exist` is the daemon's single
answer to two unrelated situations: an image built on this machine, which
has nothing to pull from at all, and a private registry that simply wants
credentials. Docker's own words fit neither, and the first thing anyone
who builds Docksentry themselves sees on `/selfupdate` is that sentence.

Naming one cause would be a confident guess. Naming both is the help —
the reader knows which of the two they are, and we do not.
"""
import os
import sys
import types


sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import i18n  # noqa: E402

checks = {}

# Driven through the real `selfupdate.run`: our own inspect and the
# `docker pull` are the environment and answer what the daemon answered;
# what the chat is told is the code's. These checks used to grep a window
# of the source around the message, which a comment in that window
# satisfied on its own (audit A27, measured: the hint's `if` turned into
# `if False and …` and every check here passed).
import selfupdate  # noqa: E402
import update_checker  # noqa: E402

OWN = "ghcr.io/me/docksentry:latest"
DENIED = ("Error response from daemon: pull access denied for "
          "ghcr.io/me/docksentry, repository does not exist or may require "
          "'docker login': denied: requested access to the resource is "
          "denied")


def told_after_pull(stderr):
    """What `/selfupdate` says when the pull fails with `stderr`."""
    said = []
    ctx = types.SimpleNamespace(
        t=i18n.get_translator("en"), config=types.SimpleNamespace(),
        send_message=lambda text, **kw: said.append(text))
    pulls = []

    def fake_run(args, **kw):
        # Asked before the pull since the F8 review: is a self-update
        # helper still watching? None is there.
        if args[:2] == ["docker", "inspect"] and args[-1].endswith(
                "_updater"):
            return types.SimpleNamespace(
                returncode=1, stdout="",
                stderr=f"Error: No such object: {args[-1]}")
        if args[:2] == ["docker", "pull"]:
            pulls.append(args)
            return types.SimpleNamespace(returncode=1, stdout="",
                                         stderr=stderr)
        raise AssertionError(f"not expected after a failed pull: {args}")

    saved = (selfupdate.subprocess.run,
             update_checker.UpdateChecker.__dict__["inspect_self"])
    selfupdate.subprocess.run = fake_run
    update_checker.UpdateChecker.inspect_self = staticmethod(lambda: {
        "Name": "/docksentry", "Image": "sha256:" + "a" * 64,
        "Created": "2026-11-01T00:00:00Z", "Config": {"Image": OWN}})
    try:
        selfupdate.run(ctx)
    finally:
        (selfupdate.subprocess.run,
         update_checker.UpdateChecker.inspect_self) = saved
    return said, pulls


en_t = i18n.get_translator("en")
hint_line = en_t("selfupdate_pull_denied_hint", image=OWN)
said, pulls = told_after_pull(DENIED)
last = said[-1] if said else ""
checks["the pull that was refused is the one for our own image"] = (
    pulls == [["docker", "pull", OWN]])
checks["the hint is added when the pull was denied"] = hint_line in last
checks["…and it rides along with the raw error, not instead of it"] = (
    hint_line in last and "pull access denied" in last
    and last.index("pull access denied") < last.index(hint_line))
said, _ = told_after_pull("ERROR: Repository Does Not Exist")
checks["…matched without caring about case"] = bool(said) and (
    hint_line in said[-1])
said, _ = told_after_pull("Error response from daemon: Get "
                          "\"https://ghcr.io/v2/\": net/http: TLS handshake "
                          "timeout")
checks["a pull that failed for another reason is unchanged"] = bool(said) and (
    hint_line not in said[-1] and "TLS handshake timeout" in said[-1])

en = i18n.get_translator("en")
hint = en("selfupdate_pull_denied_hint", image="ds/ds:latest")
checks["the image is named, not described"] = ("ds/ds:latest" in hint)
checks["both causes are offered"] = (
    "locally" in hint.lower() and "private" in hint.lower())
checks["…and the credentials are named so they can be set"] = (
    "DOCKER_USERNAME" in hint)
checks["neither cause is asserted over the other"] = (
    " or " in hint.lower())

for lang in sorted(os.listdir(os.path.join(os.path.dirname(__file__), "..",
                                           "app", "lang"))):
    code = lang[:-5]
    t = i18n.get_translator(code)
    checks[f"{code} has the hint, with the image in it"] = (
        "ds/ds:latest" in t("selfupdate_pull_denied_hint", image="ds/ds:latest"))

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
