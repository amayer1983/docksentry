#!/usr/bin/env python3
"""Which rolling tag a release moves: `latest`, `beta`, or neither.

Called by the publish workflow with the version being published and,
on stdin, the repository's tags (`git ls-remote --tags --refs origin`
output or one tag per line). Prints the tags to move, separated by a
space: `latest`, `beta`, `latest beta` or an empty line.

A release moves its channel's tag only when it ranks at or above every
tag of that channel: `latest` for releases, `beta` for anything with a
hyphen (the workflow's own pre-release rule). A release also moves
`beta` when it ranks at or above every pre-release: after 3.0.0 final,
`:beta` follows the final instead of staying on 3.0.0-beta.N, so someone
who runs `:beta` is not left on a build older than `:latest`. A hotfix
for an older line (2.19.x) ranks below the 3.0 betas and moves neither
tag once 3.0.0 is out; until then 2.19.x is the newest release, so a
2.19.x hotfix moves `latest` (measured: 2.19.6 against 2.19.5 and the
3.0.0 betas gives `latest`). Without this rule, a 2.19.x hotfix tagged after
3.0.0 moved `latest` back to 2.19, and every `:latest` install with
AUTO_SELFUPDATE would have followed it. The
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


def channels(version, tags):
    """Every rolling tag `version` moves, in the order latest, beta.

    A pre-release moves `beta` only, and only when it ranks at or above
    every release tag too. A release that moves `latest` moves
    `beta` as well when it ranks at or above every pre-release tag.
    """
    names = []
    name = channel(version, tags)[0]
    if name == "beta":
        # A pre-release published after the final it leads up to (a
        # re-run, or a run that ends later) must not pull `beta` back
        # below it.
        final = [t for t in tags if "-" not in t]
        key = changelog.version_key
        if final and key(version) < max(key(t) for t in final):
            name = ""
    if name:
        names.append(name)
    if "-" not in version and names:
        pre = [t for t in tags if "-" in t]
        key = changelog.version_key
        if not pre or key(version) >= max(key(t) for t in pre):
            names.append("beta")
    return names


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
    names = channels(version, tags)
    want = "beta" if "-" in version else "latest"
    if name and want not in names:
        final = max((t for t in tags if "-" not in t),
                    key=changelog.version_key)
        print(f"v{version} is older than v{final}; `{want}` stays where "
              f"it is.", file=sys.stderr)
    elif name:
        print(f"v{version} is the newest on `{want}`; moving it.",
              file=sys.stderr)
    else:
        print(f"v{version} is older than v{newest}; `{want}` stays on "
              f"v{newest}.", file=sys.stderr)
    if "-" not in version and "beta" in names:
        print(f"v{version} ranks above every pre-release; `beta` follows "
              f"it.", file=sys.stderr)
    print(" ".join(names))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
