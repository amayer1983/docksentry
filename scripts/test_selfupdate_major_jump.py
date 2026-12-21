#!/usr/bin/env python3
"""The jump from 2.x to 3.0 goes forward everywhere, and nothing steps back on its own.

3.0.0 is the first major since 2.0.0, and the version string is read in
more places than the self-update: the release pipeline decides from it
which rolling tag moves, `/selfupdate previous` picks its target by it,
`/changelog` and the "what's new" notice compare by it. Each is driven
here with the versions the next months will actually see — 2.19.x
hotfixes next to 3.0.0 betas, `2.20.0-beta.2 → 3.0.0-beta.1`,
`3.0.0-beta.N → 3.0.0`, `2.19.2 → 3.0.0` — rather than with 2.x pairs
that never crossed a major.

What this holds:

* the version order across the major (betas below their release, both
  above everything of 2.x, numbers compared as numbers);
* `/changelog` and the "what's new" notice across the major;
* `/selfupdate previous` on a pre-release: measured on 34331b5 it said
  "no older version" on every beta, because `"0-beta"` does not parse
  as a number (the same fault #63 had in `/changelog`);
* the old-tag hint on a pinned `:2.19.x` names 3.0.0;
* the automatic self-update does not swap onto an image whose version
  ranks below the running one — measured on 34331b5 it swapped onto
  whatever its tag pointed at;
* the publish workflow moves `latest` and `beta` only forward. Measured
  on 34331b5 its tag step moved `latest` for any tag without a hyphen,
  so a 2.19.x hotfix tagged after 3.0.0 would have put every `:latest`
  install with AUTO_SELFUPDATE back on 2.19. The workflow's own shell
  is lifted out and run against a local git remote holding the tags.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
APP = os.path.join(ROOT, "app")
sys.path.insert(0, APP)

import changelog  # noqa: E402
import selfupdate  # noqa: E402
import version  # noqa: E402
import whatsnew  # noqa: E402
from update_checker import UpdateChecker as UC  # noqa: E402
import telegram_bot  # noqa: E402

checks = {}

SAMPLE = """# Changelog

## [3.0.1-beta.1] - 2026-12-20
- **Next beta.** text

## [3.0.0] - 2026-12-15
- **Docksentry 3.0.** text

### Upgrading to 3.0
- **State-changing API calls are POST only.** text
- **A setup code on first start.** text

## [3.0.0-beta.2] - 2026-12-05
- **Second 3.0 beta.** text

## [3.0.0-beta.1] - 2026-12-01
- **First 3.0 beta.** text

## [2.19.4] - 2026-12-02
- **A 2.19 hotfix after the first 3.0 beta.** text

## [2.20.0-beta.2] - 2026-11-20
- **Last 2.20 beta.** text

## [2.19.3] - 2026-11-29
- **Hotfix.** text

## [2.19.2] - 2026-11-10
- **Older.** text
"""

# ── the order across the major ───────────────────────────────────────
ORDER = ["2.19.2", "2.19.3", "2.19.10", "2.20.0-beta.1", "2.20.0-beta.2",
         "2.20.0-beta.10", "2.20.0", "3.0.0-beta.1", "3.0.0-beta.2",
         "3.0.0-beta.10", "3.0.0", "3.0.1-beta.1", "3.0.1", "3.1.0",
         "10.0.0"]
key = changelog.version_key
checks["versions across the major sort as released, numbers as numbers"] = (
    sorted(reversed(ORDER), key=key) == ORDER)
checks["…and no two of them share a key"] = (
    len({key(v) for v in ORDER}) == len(ORDER))

# ── /changelog across the major ──────────────────────────────────────
def _vs(entries):
    return [v for v, _, _ in entries]


checks["/changelog on 2.19.3 lists the 3.0 releases as newer"] = (
    _vs(changelog.parse_entries(SAMPLE, "2.19.3"))[:5]
    == ["3.0.1-beta.1", "3.0.0", "3.0.0-beta.2", "3.0.0-beta.1", "2.19.4"])
checks["/changelog on 2.20.0-beta.2 counts 3.0.0-beta.1 as newer"] = (
    "3.0.0-beta.1" in _vs(changelog.parse_entries(SAMPLE, "2.20.0-beta.2")))
checks["/changelog on 3.0.0-beta.2 counts 3.0.0 as newer"] = (
    _vs(changelog.parse_entries(SAMPLE, "3.0.0-beta.2"))
    == ["3.0.1-beta.1", "3.0.0"])
checks["/changelog on 3.0.0 never offers a 2.x entry as newer"] = (
    _vs(changelog.parse_entries(SAMPLE, "3.0.0")) == ["3.0.1-beta.1"])
_cur = changelog.entry_for(SAMPLE, "3.0.0")
checks["the 3.0.0 entry keeps its upgrading notes"] = (
    bool(_cur) and "Upgrading to 3.0" in _cur[2]
    and "POST only" in _cur[2])

# ── what's new across the major ──────────────────────────────────────
_saved_cl = whatsnew._changelog
whatsnew._changelog = lambda: SAMPLE
try:
    _msg = whatsnew.summary("2.19.3", "3.0.0")
    _beta = whatsnew.summary("2.20.0-beta.2", "3.0.0-beta.1")
    _final = whatsnew.summary("3.0.0-beta.2", "3.0.0")
finally:
    whatsnew._changelog = _saved_cl
checks["what's new from 2.19.3 says v2.19.3 → v3.0.0"] = (
    "v2.19.3 → v3.0.0" in _msg)
checks["…with the 3.0.0 headlines, upgrading notes included"] = (
    "Docksentry 3.0" in _msg and "POST only" in _msg
    and "Hotfix" not in _msg)
checks["…and links the 3.0.0 release"] = (
    "/releases/tag/v3.0.0" in _msg)
checks["what's new from the last 2.20 beta onto 3.0.0-beta.1"] = (
    "v2.20.0-beta.2 → v3.0.0-beta.1" in _beta
    and "First 3.0 beta" in _beta and "Last 2.20" not in _beta)
checks["what's new from a 3.0 beta onto the final"] = (
    "v3.0.0-beta.2 → v3.0.0" in _final and "Docksentry 3.0" in _final)

# ── /selfupdate previous ─────────────────────────────────────────────
_ctx = types.SimpleNamespace(t=lambda k, **kw: f"<{k}>")
_saved_fetch, _saved_ver = changelog.fetch, version.VERSION
changelog.fetch = lambda *a, **k: (True, SAMPLE)
PREV = {
    # running → the target `previous` resolves to
    "3.0.0-beta.1": "2.19.4",
    "3.0.0-beta.2": "2.19.4",
    "2.20.0-beta.2": "2.19.4",
    "3.0.1-beta.1": "3.0.0",
    "3.0.0": "2.19.4",
    "2.19.4": "2.19.3",
    "2.19.3": "2.19.2",
}
_prev = {}
try:
    for _run, _want in PREV.items():
        version.VERSION = _run
        _prev[_run] = selfupdate.resolve_target(
            _ctx, "amayer1983/docksentry:latest", "previous")
    version.VERSION = "2.19.2"
    _oldest = selfupdate.resolve_target(
        _ctx, "amayer1983/docksentry:latest", "previous")
finally:
    changelog.fetch, version.VERSION = _saved_fetch, _saved_ver
for _run, _want in PREV.items():
    checks[f"/selfupdate previous on {_run} goes to {_want}"] = (
        _prev[_run] == (f"amayer1983/docksentry:{_want}", None))
checks["…and on the oldest release it says there is none"] = (
    _oldest == (None, "<selfupdate_previous_none>"))
for _run, _got in _prev.items():
    if _got != (f"amayer1983/docksentry:{PREV[_run]}", None):
        print(f"      → previous on {_run}: {_got}")

# ── the pinned-tag hint names 3.0.0 ──────────────────────────────────
changelog.fetch = lambda *a, **k: (True, SAMPLE)
try:
    _latest = selfupdate.latest_released_version(_ctx)
finally:
    changelog.fetch = _saved_fetch
checks["the newest release behind a pinned :2.19.3 is 3.0.0, not a beta"] = (
    _latest == (3, 0, 0))


# ── the automatic self-update does not step back ─────────────────────
class _Proc:
    def __init__(self, out="", rc=0):
        self.stdout, self.stderr, self.returncode = out, "", rc


def _auto(running, label, inspect=("sha256:new||2026-12-15T00:00:00Z", 0),
          image="sha256:old", chat=False):
    """Drive the real `_check_selfupdate_auto_locked` with a pull that
    found a different image carrying `label`, and `inspect` as what the
    inspect after the pull printed and returned. Returns (result,
    swapped, announced, printed)."""
    import contextlib
    import io
    swapped, announced = [], []
    fake = types.SimpleNamespace(
        t=lambda k, **kw: f"<{k}>",
        config=types.SimpleNamespace(
            deferred_check_file=os.devnull,
            **({"bot_token": "t", "chat_id": "1"} if chat else {})),
        announce_urgent=announced.append,
        _selfupdate_ctx=lambda: fake)

    def run(args, **kw):
        if args[:2] == ["docker", "pull"]:
            return _Proc()
        if args[:2] == ["docker", "inspect"]:
            return _Proc(*inspect)
        return _Proc(rc=1)

    saved = (telegram_bot.subprocess, UC.inspect_self, UC.image_version_label,
             selfupdate.swap, selfupdate.save_history, version.VERSION)
    telegram_bot.subprocess = types.SimpleNamespace(run=run)
    UC.inspect_self = staticmethod(lambda *a, **k: {
        "Config": {"Image": "amayer1983/docksentry:latest"},
        "Image": image, "Created": "2026-11-29T00:00:00Z",
        "Name": "/docksentry"})
    UC.image_version_label = staticmethod(lambda *a, **k: label)
    def _swap(*a, **k):
        # As a swap that launched its helper leaves it: the flag up. One
        # that leaves it down did not happen, and the check then answers
        # False (F4 review).
        swapped.append(a)
        a[0]._swap_in_flight = True
    selfupdate.swap = _swap
    selfupdate.save_history = lambda *a, **k: None
    version.VERSION = running
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            res = telegram_bot.TelegramBot._check_selfupdate_auto_locked(fake)
    finally:
        (telegram_bot.subprocess, UC.inspect_self, UC.image_version_label,
         selfupdate.swap, selfupdate.save_history, version.VERSION) = saved
    return res, bool(swapped), announced, out.getvalue()


res, sw, ann, log = _auto("3.0.0", "2.19.4")
_, _, _, log_chat = _auto("3.0.0", "2.19.4", chat=True)
checks["the automatic self-update does not swap 3.0.0 for a 2.19.4 image"] = (
    sw is False and res is False)
checks["…tells nobody an update was found"] = ann == []
checks["…and the log names both versions and the way back on purpose"] = (
    "2.19.4" in log_chat and "3.0.0" in log_chat
    and "/selfupdate 2.19.4" in log_chat
    and "the image tag :2.19.4 in your compose file" in log_chat)
checks["…including one without a chat: the compose tag"] = (
    "the image tag :2.19.4 in your compose file" in log
    and "/selfupdate" not in log)
res, sw, _, _ = _auto("3.0.0-beta.2", "2.20.0-beta.2")
checks["…nor a 3.0 beta for a 2.20 beta"] = sw is False and res is False

# A label that could not be read is not an image without one: the
# automatic self-update waits for the next tick, no swap, and says why in
# the log (an image without a label is taken as before).
try:
    from update_checker import UnreadableLabel as _Unreadable
except ImportError:
    _Unreadable = str
res, sw, ann, log = _auto("3.0.0", _Unreadable())
checks["the automatic self-update does not swap onto an image whose label "
       "could not be read"] = sw is False and res is False and ann == []
checks["…the log says the label could not be read and that it asks again"] = (
    "could not be read" in log and "Asking again" in log)
res, sw, ann, log = _auto("3.0.0", "")
checks["…an image without a label is taken as before (control)"] = (
    sw is True)


def _older_with(run):
    """`older_than_running` against a daemon that answers as `run` does."""
    import container_backend
    saved = container_backend.default_backend
    container_backend.default_backend = lambda *a, **k: types.SimpleNamespace(
        run=run)
    try:
        return selfupdate.older_than_running("amayer1983/docksentry:latest")
    finally:
        container_backend.default_backend = saved


def _timeout(*a, **k):
    import subprocess
    raise subprocess.TimeoutExpired(a[0], 10)


checks["older_than_running: a label read that times out is unknown (None), "
       "not 'not older'"] = _older_with(_timeout) is None
checks["…an inspect the daemon refuses is unknown too"] = _older_with(
    lambda *a, **k: _Proc(rc=1)) is None
checks["…an image with no label is '' (as before)"] = _older_with(
    lambda *a, **k: _Proc("<no value>\n")) == ""
checks["…a label that is older than the running version is named"] = (
    _older_with(lambda *a, **k: _Proc("0.0.1\n")) == "0.0.1")

# An inspect that fails after a good pull reads no image id, and "" is
# not the running id: that is no update found, it is no answer.
res, sw, ann, log = _auto("3.0.0", "", inspect=("", 1))
checks["an inspect that fails after the pull swaps nothing"] = (
    sw is False and res is False and ann == [])
checks["…and the log says the inspect failed"] = (
    "FAILED" in log and "inspect" in log and "update found" not in log)
res, sw, ann, _ = _auto("3.0.0", "", inspect=("", 0))
checks["…nor does one that answers with no id"] = (
    sw is False and res is False and ann == [])


def _manual(inspect, image="sha256:old"):
    """Drive the real `selfupdate.run` (manual /selfupdate, no target)
    with a good pull and `inspect` as the inspect's (stdout, rc).
    Returns (swapped, said)."""
    swapped, said = [], []
    ctx = types.SimpleNamespace(
        t=lambda k, **kw: f"<{k}>{kw.get('error', '')}",
        send_message=lambda text, **k: said.append(text),
        tell=lambda text, **k: said.append(text),
        config=types.SimpleNamespace())

    def run(args, **kw):
        if args[:2] == ["docker", "pull"]:
            return _Proc()
        if args[:2] == ["docker", "inspect"]:
            return _Proc(*inspect)
        return _Proc(rc=1)

    saved = (selfupdate.subprocess, UC.inspect_self, selfupdate.swap,
             selfupdate.save_history, selfupdate.version_line,
             UC.image_version_label)
    selfupdate.subprocess = types.SimpleNamespace(run=run)
    # A pulled image with no version label, as before C10: the manual
    # door now reads the label (never backwards by accident), and the
    # real one asks this machine's daemon about the image of this name.
    UC.image_version_label = staticmethod(lambda *a, **k: "")
    UC.inspect_self = staticmethod(lambda *a, **k: {
        "Config": {"Image": "amayer1983/docksentry:latest"},
        "Image": image, "Created": "2026-11-29T00:00:00Z",
        "Name": "/docksentry"})
    selfupdate.swap = lambda *a, **k: swapped.append(a)
    selfupdate.save_history = lambda *a, **k: None
    selfupdate.version_line = lambda *a, **k: ""
    try:
        selfupdate.run(ctx)
    finally:
        (selfupdate.subprocess, UC.inspect_self, selfupdate.swap,
         selfupdate.save_history, selfupdate.version_line,
         UC.image_version_label) = saved
    return bool(swapped), said


sw, said = _manual(("", 1))
checks["a manual /selfupdate whose inspect fails swaps nothing"] = (
    sw is False and not any("<selfupdate_found>" in x for x in said))
checks["…and says it failed"] = any("<selfupdate_failed>" in x for x in said)
sw, said = _manual(("sha256:new||2026-12-15T00:00:00Z", 0))
checks["…while one whose inspect answers still swaps"] = (
    sw is True and any("<selfupdate_found>" in x for x in said))

# The same image under two spellings of its id (C3): the Podman CLI
# gives an id bare where Docker writes `sha256:…`. Compared raw, that
# read as a different image and swapped on every pass.
_HEX = "ab" * 32
for _mine, _theirs, _how in (("sha256:" + _HEX, _HEX, "prefixed running, "
                              "bare pulled"),
                             (_HEX, "sha256:" + _HEX, "bare running, "
                              "prefixed pulled")):
    sw, said = _manual((_theirs + "||2026-12-15T00:00:00Z", 0), image=_mine)
    checks[f"C3: a manual /selfupdate, {_how} id of the same image: no "
           f"swap"] = sw is False and not any(
               "<selfupdate_found>" in x for x in said)
    res, sw, ann, _ = _auto("3.0.0", "3.0.1",
                            inspect=(_theirs + "||2026-12-15T00:00:00Z", 0),
                            image=_mine)
    checks[f"C3: the automatic one, {_how} id of the same image: no swap"] = (
        sw is False and res is False and ann == [])
sw, said = _manual(("cd" * 32 + "||2026-12-15T00:00:00Z", 0),
                   image="sha256:" + _HEX)
checks["C3, other way: a different image in the other spelling still swaps"] = (
    sw is True)
res, sw, ann, _ = _auto("3.0.0", "3.0.1",
                        inspect=("cd" * 32 + "||2026-12-15T00:00:00Z", 0),
                        image="sha256:" + _HEX)
checks["C3, other way: …in the automatic one too"] = (
    sw is True and res is True)

for _run, _lab, _what in (
        ("2.19.3", "3.0.0", "2.19.3 onto 3.0.0"),
        ("2.20.0-beta.2", "3.0.0-beta.1", "2.20.0-beta.2 onto 3.0.0-beta.1"),
        ("3.0.0-beta.10", "3.0.0", "3.0.0-beta.10 onto 3.0.0"),
        ("3.0.0", "3.0.0", "3.0.0 onto a rebuilt 3.0.0"),
        ("3.0.0", "", "an image without a version label"),
        ("3.0.0", "nightly", "an image whose label is no version")):
    res, sw, ann, _ = _auto(_run, _lab)
    checks[f"the automatic self-update goes from {_what}"] = (
        sw is True and res is True and len(ann) == 1)


# ── the publish workflow moves latest and beta only forward ──────────
WORKFLOW = os.path.join(ROOT, ".github", "workflows", "docker-publish.yml")


def _step(name):
    """The `run: |` block of the step called `name`, by indentation."""
    lines = open(WORKFLOW, encoding="utf-8").read().splitlines()
    out, state, indent = [], None, None
    for line in lines:
        if state is None:
            if re.match(r"\s*- name: %s\s*$" % re.escape(name), line):
                state = "step"
            continue
        if state == "step":
            if re.match(r"\s*run: \|\s*$", line):
                state = "run"
            elif re.match(r"\s*- name:", line):
                break
            continue
        if not line.strip():
            out.append("")
            continue
        lead = len(line) - len(line.lstrip())
        if indent is None:
            indent = lead
        if lead < indent:
            break
        out.append(line[indent:])
    return "\n".join(out).strip()


SH = _step("Extract version from tag")
checks["the tag step is in the publish workflow"] = "GITHUB_OUTPUT" in SH
SH = (SH.replace("${{ github.ref }}", "$GITHUB_REF")
      .replace("${{ env.DOCKERHUB_IMAGE }}", "hub/ds")
      .replace("${{ env.GHCR_IMAGE }}", "ghcr/ds"))
_GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
        "-c", "init.defaultBranch=main", "-c", "commit.gpgsign=false",
        "-c", "tag.gpgsign=false"]


def _publish(ref, tags, origin=True):
    """Run the tag step for `ref` in a checkout whose origin holds
    `tags`. Returns (exit code, the image tags it hands the build, log)."""
    d = tempfile.mkdtemp(prefix="majorjump-")
    try:
        org = os.path.join(d, "origin")
        os.makedirs(org)
        subprocess.run(_GIT + ["init", "-q"], cwd=org, check=True)
        subprocess.run(_GIT + ["commit", "-q", "--allow-empty", "-m", "x"],
                       cwd=org, check=True)
        for t in tags:
            subprocess.run(_GIT + ["tag", t], cwd=org, check=True)
        co = os.path.join(d, "checkout")
        os.makedirs(co)
        subprocess.run(_GIT + ["init", "-q"], cwd=co, check=True)
        if origin:
            subprocess.run(_GIT + ["remote", "add", "origin", org], cwd=co,
                           check=True)
        for sub in ("app", "scripts"):
            os.symlink(os.path.join(ROOT, sub), os.path.join(co, sub))
        outf = os.path.join(d, "out")
        open(outf, "w").close()
        env = dict(os.environ, GITHUB_REF=ref, GITHUB_OUTPUT=outf,
                   DOCKERHUB_ENABLED="true", PYTHONDONTWRITEBYTECODE="1")
        r = subprocess.run(["bash", "-e", "-c", SH], cwd=co, env=env,
                           capture_output=True, text=True, timeout=60)
        got = [l for l in open(outf, encoding="utf-8").read().splitlines()
               if l.startswith(("hub/", "ghcr/"))]
        return r.returncode, sorted(got), r.stdout + r.stderr
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _images(version_tag, rolling):
    out = [f"hub/ds:{version_tag}", f"ghcr/ds:{version_tag}"]
    for r in (rolling.split() if rolling else []):
        out += [f"hub/ds:{r}", f"ghcr/ds:{r}"]
    return sorted(out)


PUBLISH = [
    # (what, tag pushed, tags on the remote, rolling tag it may move)
    ("3.0.0 moves latest, and beta follows the final", "v3.0.0",
     ["v2.19.3", "v3.0.0-beta.2", "v3.0.0"], "latest beta"),
    ("3.0.1 after 3.0.0 moves both again", "v3.0.1",
     ["v3.0.0-beta.2", "v3.0.0", "v3.0.1"], "latest beta"),
    ("a re-run of 3.0.0 after 3.0.1 moves neither", "v3.0.0",
     ["v3.0.0-beta.2", "v3.0.0", "v3.0.1"], None),
    ("a 2.20 final next to the 3.0 betas leaves beta on them", "v2.20.0",
     ["v2.19.3", "v3.0.0-beta.2", "v2.20.0"], "latest"),
    ("a 2.19 hotfix after 3.0.0 leaves latest alone", "v2.19.4",
     ["v2.19.3", "v3.0.0", "v2.19.4"], None),
    ("a 2.19 hotfix before 3.0.0 is final still moves latest", "v2.19.4",
     ["v2.19.3", "v3.0.0-beta.1", "v2.19.4"], "latest"),
    ("3.0.0-beta.1 moves beta past the 2.20 betas", "v3.0.0-beta.1",
     ["v2.20.0-beta.3", "v2.19.3", "v3.0.0-beta.1"], "beta"),
    ("a re-run of the last beta after 3.0.0 leaves beta on the final",
     "v3.0.0-beta.8",
     ["v3.0.0-beta.1", "v3.0.0-beta.8", "v2.19.4", "v3.0.0"], None),
    ("a beta that ranks above the newest final still moves beta",
     "v3.0.1-beta.1",
     ["v3.0.0-beta.8", "v3.0.0", "v3.0.1-beta.1"], "beta"),
    ("a 2.20 beta after 3.0.0-beta.1 leaves beta alone", "v2.20.0-beta.4",
     ["v3.0.0-beta.1", "v2.20.0-beta.4"], None),
    ("beta.10 counts above beta.9", "v3.0.0-beta.10",
     ["v3.0.0-beta.9", "v3.0.0-beta.10"], "beta"),
    ("the first 3.0.1 beta moves beta", "v3.0.1-beta.1",
     ["v3.0.0", "v3.0.0-beta.10", "v3.0.1-beta.1"], "beta"),
    ("a re-run of 3.0.0 after 3.0.1 leaves latest on 3.0.1", "v3.0.0",
     ["v3.0.0", "v3.0.1"], None),
]
for what, tag, tags, rolling in PUBLISH:
    rc, got, out = _publish(f"refs/tags/{tag}", tags)
    ok = rc == 0 and got == _images(tag[1:], rolling)
    checks[f"publish: {what}"] = ok
    if not ok:
        print(f"      → {tag} with {tags}: exit {rc}, {got}")

rc, got, out = _publish("refs/tags/v2.19.4", ["v2.19.4", "v3.0.0"])
checks["…and the log says why latest stays where it is"] = (
    "3.0.0" in out and "latest" in out)

rc, got, out = _publish("refs/tags/v3.0.0", [], origin=False)
checks["no tag list, no build: the step fails"] = rc != 0
checks["…and says it could not read the tags"] = (
    "could not read the release tags" in out.lower())

rc, got, out = _publish("refs/tags/v3.0.0", ["v2.19.3"])
checks["a tag list without the tag being published fails the step"] = (
    rc != 0)

rc, got, _ = _publish("refs/heads/main", [], origin=False)
checks["a run without a tag still builds :dev, tag list or not"] = (
    rc == 0 and got == ["ghcr/ds:dev", "hub/ds:dev"])

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
