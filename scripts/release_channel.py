#!/usr/bin/env python3
"""Which rolling tag a release moves: `latest`, `beta`, or neither.

Called by the publish workflow with the version being published and,
on stdin, the repository's tags (`git ls-remote --tags --refs origin`
output or one tag per line). Prints `latest`, `beta` or an empty line.

A release moves its channel's tag only when it ranks at or above every
tag of that channel: `latest` for releases, `beta` for anything with a
hyphen (the workflow's own pre-release rule). Without this, a 2.19.x
hotfix tagged after 3.0.0 moved `latest` back to 2.19, and every
`:latest` install with AUTO_SELFUPDATE would have followed it. The
order is the changelog's (`changelog.version_key`), so the app and the
pipeline cannot disagree about which version is newer.

Exits 1, printing nothing to stdout, when the list does not hold the tag
being published: an empty or cut-off list is no basis for moving
anything.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "app"))
import changelog  # noqa: E402


def tags_from(lines):
    """Tag names without the `v`, from ls-remote lines or bare names."""
    out = []
    for line in lines:
        ref = line.strip().split()[-1] if line.strip() else ""
        ref = ref.rsplit("refs/tags/", 1)[-1]
        if ref.endswith("^{}"):
            ref = ref[:-3]
        if ref.startswith("v") and len(ref) > 1:
            out.append(ref[1:])
    return out


def channel(version, tags):
    """(rolling tag or "", the newest tag of that channel)."""
    pre = "-" in version
    name = "beta" if pre else "latest"
    same = [t for t in tags if ("-" in t) == pre]
    newest = max(same, key=changelog.version_key) if same else version
    key = changelog.version_key
    if key(version) >= key(newest):
        return name, newest
    return "", newest


def main(argv):
    if len(argv) != 2:
        print("usage: release_channel.py VERSION < tags", file=sys.stderr)
        return 2
    version = argv[1]
    tags = tags_from(sys.stdin.read().splitlines())
    if version not in tags:
        print(f"The tag list ({len(tags)} tags) does not hold v{version}, "
              f"so it cannot say which tags are newer.", file=sys.stderr)
        return 1
    name, newest = channel(version, tags)
    want = "beta" if "-" in version else "latest"
    if name:
        print(f"v{version} is the newest on `{want}`; moving it.",
              file=sys.stderr)
    else:
        print(f"v{version} is older than v{newest}; `{want}` stays on "
              f"v{newest}.", file=sys.stderr)
    print(name)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
