#!/usr/bin/env python3
"""The Status page never offers `docker rm` for an original an update kept.

The "Leftover update backups" card listed every stopped `<name>_old`
beside a running `<name>` and offered `docker rm` for all of them, as
"stopped copies of containers that updated successfully — safe to
remove". Three kinds of `<name>_old` are none of that:

- the container an update started from, kept with a note for the next
  start of Docksentry after the update failed or was cut off — the only
  copy that ran, while the new `<name>` may be broken;
- the same container after that start named it beside `<name>` ("check
  which one to keep") and dropped the note;
- Docksentry's own `<own>_old`, the previous version a self-update falls
  back to, which a cut-off watch or the start leaves stopped.

They are named on a card of their own now, with words that say what
they are and no command. A leftover nothing points to keeps the
`docker rm` advice.

Rendered for real, as in test_leftover_not_during_update.py: the page
handler with the daemon, the container store, the checker's two getters,
the page frame and the container list stood in for, the kept notes written where
the update writes them, and the start's own recovery driven through the
branches that keep both containers.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import container_backend  # noqa: E402
import recovery  # noqa: E402
import selfupdate  # noqa: E402
import web_ui  # noqa: E402
from i18n import get_translator  # noqa: E402
from update_checker import UpdateChecker  # noqa: E402

checks = {}

TOUCHING = ("rm", "stop", "kill", "rename", "start", "restart",
            "container", "system", "create", "run")


class Daemon(container_backend.DockerBackend):
    """`ps -a` answers from its list; everything else is refused."""

    def __init__(self, names):
        self.names = list(names)
        self.calls = []

    def run(self, args, **kw):
        args = list(args)
        self.calls.append(args)
        if args[:1] == ["ps"] and "-a" in args:
            return subprocess.CompletedProcess(
                args, 0, "\n".join(self.names) + "\n", "")
        return subprocess.CompletedProcess(args, 1, "", "stand-in: refused")


class Inspector:
    """What recovery asks while it decides: the Id and whether a
    container runs. Nothing else is answered."""

    name = "local"

    def __init__(self, ids, running):
        self.ids = dict(ids)
        self.running = dict(running)
        self.calls = []

    def run(self, args, **kw):
        args = list(args)
        self.calls.append(args)
        if args[:2] == ["inspect", "--format"] and len(args) == 4:
            fmt, name = args[2], args[3]
            if fmt == "{{.Id}}" and name in self.ids:
                return subprocess.CompletedProcess(args, 0,
                                                   self.ids[name] + "\n", "")
            if fmt == "{{.State.Running}}" and name in self.running:
                return subprocess.CompletedProcess(
                    args, 0, "true\n" if self.running[name] else "false\n",
                    "")
        return subprocess.CompletedProcess(args, 1, "", "stand-in: refused")

    def rm(self, *a, **kw):
        self.calls.append(["rm", *a])
        return subprocess.CompletedProcess(["rm"], 0, "", "")


class _Store:
    def get_pinned(self): return []
    def get_autoupdate(self): return []
    def get_ask_before_major(self): return []
    def get_groups(self): return {}
    def get_notes(self): return {}
    def get_links(self): return {}
    def get_pending_major(self): return {}
    def is_protect_stop(self, name): return False
    def is_trust_running(self, name): return False
    def get_cooldown(self, name): return 0


class _Checker:
    def _own_container_name(self): return "docksentry"
    def get_disk_usage(self): return 42.0, 1, 2
    def read_advisories(self): return {}


def _config(data_dir, language="en"):
    missing = "/nonexistent/docksentry-test"
    return types.SimpleNamespace(
        language=language, auto_selfupdate=False, ui_mode="advanced",
        debug=False, disk_warn_percent=85, status_view="table",
        pending_file=missing, history_file=missing, maintenance_file=missing,
        data_dir=data_dir,
        inflight_file=os.path.join(data_dir, "update_inflight.json"))


def render(cfg, daemon, running, remote=None, store=None):
    """The Status page. `remote`: (host, daemon, running) for a second
    host's view, built by the page's own `_status_view` with the same
    own name the page hands every host."""
    cls = web_ui.create_handler(
        cfg, _Checker(), bot=types.SimpleNamespace(
            engine=types.SimpleNamespace(updating={})),
        store=store or _Store(), backend=daemon)
    h = cls.__new__(cls)
    h.path = "/"
    if remote is not None:
        _views = h._host_views
        r_host, r_daemon, r_running = remote

        def _with_remote(multi=None, store_for=None, own_name=""):
            return _views(multi, store_for, own_name) + [h._status_view(
                r_host, _Store(), [
                    {"name": n, "image": f"{n}:1", "health": "healthy",
                     "labels": {}, "version": "",
                     "short_id": "abc123456789"} for n in r_running],
                own_name, host_backend=r_daemon)]
        h._host_views = _with_remote
    out = {}
    h._send_html = lambda html, status=200: out.update(html=html)
    h._render_page = lambda content, active=None, wide=None: content
    h._get_containers = lambda: [
        {"name": n, "image": f"{n}:1", "health": "healthy", "labels": {},
         "version": "", "short_id": "abc123456789"} for n in running]
    h._get_pending = lambda host=None: []
    h._page_status()
    return out.get("html", "")


def rm_line(page):
    """The `docker rm …` command the page offers, or "" for none."""
    for line in page.split("\n"):
        if "docker rm " in line:
            return line
    return ""


def offers_rm(page, name):
    return name in rm_line(page).replace("</pre>", " ").split()


def write_note(cfg, name, **extra):
    rec = {"name": name, "old_name": f"{name}_old", "image": f"{name}:1",
           "host": "local", "ts": time.time()}
    rec.update(extra)
    path = recovery.kept_path(cfg, "local", name)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rec, f)
    return path


en = get_translator("en")
LEFT = en("web_leftover_title")
KEPT = en("web_kept_old_title")

RUNNING = ["nginx", "web", "docksentry"]
NAMES = ["nginx", "nginx_old", "web", "web_old", "docksentry",
         "docksentry_old"]

# ── nothing kept: the old advice, for all of them but our own ────────
d0 = tempfile.mkdtemp()
cfg0 = _config(d0)
daemon = Daemon(NAMES)
page = render(cfg0, daemon, RUNNING)
checks["a leftover no note points to is still offered docker rm"] = (
    LEFT in page and offers_rm(page, "nginx_old"))
checks["…and so is web_old while no note points to it"] = (
    offers_rm(page, "web_old"))

# ── our own <own>_old ────────────────────────────────────────────────
checks["Docksentry's own <own>_old is not offered docker rm"] = (
    not offers_rm(page, "docksentry_old"))
checks["…it is named on the kept card, as the version before"] = (
    KEPT in page
    and en("web_kept_old_self", name="<code>docksentry_old</code>") in page)

# ── a kept note (the hold before the next start) ─────────────────────
d1 = tempfile.mkdtemp()
cfg1 = _config(d1)
write_note(cfg1, "web", id="sha-orig", ran=True, failed=True)
page = render(cfg1, Daemon(NAMES), RUNNING)
checks["a <name>_old a kept note points to is not offered docker rm"] = (
    not offers_rm(page, "web_old"))
checks["…it is named on the kept card instead"] = (
    KEPT in page and "<code>web_old</code>" in page
    and en("web_kept_old_intro", count=1) in page)
checks["…the kept names have a gap before the next sentence"] = (
    '<p style="margin-bottom:12px"><code>web_old</code></p>' in page)
checks["…the real leftover beside it keeps the advice"] = (
    offers_rm(page, "nginx_old"))
checks["the kept card offers no command at all"] = (
    "docker rm" not in page.split(KEPT, 1)[-1].split("</div>", 1)[0])

# At any age: the start has not looked at it yet.
d2 = tempfile.mkdtemp()
cfg2 = _config(d2)
write_note(cfg2, "web", id="sha-orig", ts=time.time() - 3 * 86400)
page = render(cfg2, Daemon(NAMES), RUNNING)
checks["…also where the note is older than a day"] = (
    not offers_rm(page, "web_old") and "<code>web_old</code>" in page)

# A note for another host says nothing about this one's web_old.
d3 = tempfile.mkdtemp()
cfg3 = _config(d3)
_p = recovery.kept_path(cfg3, "nas", "web")
with open(_p, "w", encoding="utf-8") as f:
    json.dump({"name": "web", "old_name": "web_old", "host": "nas",
               "ts": time.time()}, f)
page = render(cfg3, Daemon(NAMES), RUNNING)
checks["a kept note of another host leaves this host's web_old a leftover"] = (
    offers_rm(page, "web_old"))


# ── another host ─────────────────────────────────────────────────────
# A `docksentry` there is somebody else's, so its `_old` is a leftover
# like any other; a kept note of that host holds its `web_old`, named
# with the host.
d5 = tempfile.mkdtemp()
cfg5 = _config(d5)
_p = recovery.kept_path(cfg5, "nas", "web")
with open(_p, "w", encoding="utf-8") as f:
    json.dump({"name": "web", "old_name": "web_old", "host": "nas",
               "ts": time.time()}, f)
page = render(cfg5, Daemon(["nginx"]), ["nginx"],
              remote=("nas", Daemon(NAMES), RUNNING))
checks["on another host, a docksentry_old is a leftover like any other"] = (
    offers_rm(page, "docksentry_old")
    and "<code>docksentry_old</code>" not in page)
checks["…and its kept web_old is on the kept card, with the host"] = (
    not offers_rm(page, "web_old") and "<code>web_old @nas</code>" in page)

# ── a note the page cannot read ──────────────────────────────────────
_kp = recovery.kept_paths


def _broken(*a, **kw):
    raise OSError("stand-in: unreadable")


recovery.kept_paths = _broken
try:
    page = render(_config(tempfile.mkdtemp()), Daemon(NAMES), RUNNING)
finally:
    recovery.kept_paths = _kp
checks["where reading the notes raises, no docker rm is offered at all"] = (
    not rm_line(page) and "<code>nginx_old</code>" in page)

# ── after the start named both and dropped the note ──────────────────
def after_start(label, note, ids, running, path_is_journal=False,
                stays=None):
    """Write `note`, run the start's recovery for it, render. Returns
    (the key recovery said, the page)."""
    d = tempfile.mkdtemp()
    cfg = _config(d)
    if path_is_journal:
        with open(recovery.inflight_path(cfg, "local"), "w",
                  encoding="utf-8") as f:
            json.dump(note, f)
        path = None
    else:
        path = write_note(cfg, "web", **{k: v for k, v in note.items()
                                         if k not in ("name", "old_name")})
    be = Inspector(ids, running)
    saved = selfupdate.stays_up
    if stays is not None:
        selfupdate.stays_up = lambda *a, **kw: stays
    try:
        said = recovery.recover_interrupted_update(
            cfg, be, None, host="local", path=path,
            names=lambda: {"nginx", "nginx_old", "web", "web_old",
                           "docksentry", "docksentry_old"})
    finally:
        selfupdate.stays_up = saved
    gone = not recovery.kept_paths(cfg, "local") and not os.path.exists(
        recovery.inflight_path(cfg, "local"))
    return said, gone, render(cfg, Daemon(NAMES), RUNNING), cfg, be


said, gone, page, cfg_both, be_both = after_start(
    "kept_both", {"name": "web", "id": "sha-new-never-ran"},
    ids={"web": "sha-other", "web_old": "sha-orig"}, running={})
checks["(the start said kept_both and dropped the note)"] = (
    said.startswith("recovery_kept_both") and gone)
checks["after the start named both (kept_both), web_old is not offered "
       "docker rm"] = not offers_rm(page, "web_old")
checks["…it is on the kept card"] = "<code>web_old</code>" in page
checks["…and the start removed nothing to get there"] = not [
    c for c in be_both.calls if c[:1] in (["rm"], ["rename"], ["start"])]

said, gone, page, _c, _b = after_start(
    "rollback_unfinished",
    {"name": "web", "id": "sha-orig", "failed": True},
    ids={"web": "sha-new-broken", "web_old": "sha-orig"}, running={})
checks["(the start said rollback_unfinished and dropped the note)"] = (
    said.startswith("recovery_rollback_unfinished") and gone)
checks["after a rollback that did not finish, web_old is not offered "
       "docker rm"] = not offers_rm(page, "web_old")

said, gone, page, _c, _b = after_start(
    "new_not_running",
    {"name": "web", "old_name": "web_old", "host": "local",
     "ts": time.time(), "id": "sha-orig"},
    ids={}, running={}, path_is_journal=True, stays=(False, "restarting"))
checks["(the start said new_not_running and dropped the note)"] = (
    said.startswith("recovery_new_not_running") and gone)
checks["after a new container that does not stay up, web_old is not "
       "offered docker rm"] = not offers_rm(page, "web_old")

said, gone, page, _c, _b = after_start(
    "kept_running_beside",
    {"name": "web", "id": "sha-new", "backup_id": "sha-orig", "ran": True},
    ids={"web": "sha-new", "web_old": "sha-orig"}, running={"web": True})
checks["(the start said kept_running_beside and dropped the note)"] = (
    said.startswith("recovery_kept_running_beside") and gone)
checks["after the start named web_old beside a running web, it is not "
       "offered docker rm"] = not offers_rm(page, "web_old")

# A later update cut before its rename carried the earlier note over
# (`backup_id`), and web did not run before it: both named as both.
said, gone, page, _c, _b = after_start(
    "kept_both carried",
    {"name": "web", "id": "sha-new", "backup_id": "sha-orig"},
    ids={"web": "sha-new", "web_old": "sha-orig"}, running={"web": False})
checks["(the start said kept_both for a carried note and dropped it)"] = (
    said.startswith("recovery_kept_both") and gone)
checks["after the start named both from a carried note, web_old is not "
       "offered docker rm"] = not offers_rm(page, "web_old")

# The ordinary end: the swap finished and the new web stays up. The start
# removes the backup itself and names nothing, so it is not kept.
said, gone, page, cfg_ok, be_ok = after_start(
    "done",
    {"name": "web", "old_name": "web_old", "host": "local",
     "ts": time.time(), "id": "sha-orig"},
    ids={}, running={}, path_is_journal=True, stays=(True, ""))
checks["(a swap that finished: the start removes web_old and says nothing)"] = (
    said == "" and any(c[:1] == ["rm"] for c in be_ok.calls))
checks["…and a web_old found there later is a leftover again"] = (
    offers_rm(page, "web_old"))

# What the start remembered, read only for the host and name it is
# about (two hosts can map to one file name, `kept_path`).
# Before B1 there is no such thing: these two read as red; a tree that old
# still raises further down, at the first check that needs the new
# recovery code (measured against beta.1: AttributeError).
_said_path = getattr(recovery, "said_path", lambda *a: "")
_said_orig = getattr(recovery, "said_original", lambda *a: "")
_sp = _said_path(cfg_both, "local", "web")
checks["the start remembers web_old for web on its host"] = (
    _said_orig(cfg_both, "local", "web") == "web_old")
if _sp and os.path.exists(_sp):
    with open(_sp, encoding="utf-8") as f:
        _rec = json.load(f)
    with open(_sp, "w", encoding="utf-8") as f:
        json.dump(dict(_rec, host="other"), f)
    checks["…and the same file written for another host says nothing "
           "here"] = _said_orig(cfg_both, "local", "web") == ""
    with open(_sp, "w", encoding="utf-8") as f:
        json.dump(_rec, f)
else:
    checks["…and the same file written for another host says nothing "
           "here"] = False

# ── a later update of web that ends with web running ────────────────
# That update cleared the original at its start (the hold ended with the
# start's message), so a web_old found after it is a new leftover.
_uc = UpdateChecker(cfg_both, backend=Inspector({}, {}))
_uc._drop_kept("web")
page = render(cfg_both, Daemon(NAMES), RUNNING)
checks["once a later update of web ends with web running, its web_old is "
       "a leftover again"] = offers_rm(page, "web_old")

# ── a host's journal the start left for the next start ──────────────
# A host that does not answer at start (a NAS slower than Docksentry
# after a power cut) keeps its journal where it is: no kept note, nothing
# remembered. With nothing in flight on that host, the journal names the
# container an update was cut off from.
d6 = tempfile.mkdtemp()
cfg6 = _config(d6)
with open(recovery.inflight_path(cfg6, "nas"), "w", encoding="utf-8") as f:
    json.dump({"name": "web", "old_name": "web_old", "host": "nas",
               "ts": time.time(), "id": "sha-orig"}, f)


def _no_answer():
    raise RuntimeError("stand-in: no answer")


said = recovery.recover_interrupted_update(
    cfg6, Inspector({}, {}), None, host="nas", path=None, names=_no_answer)
checks["(the start could not reach nas and left its journal)"] = (
    said.startswith("recovery_host_unreachable")
    and os.path.exists(recovery.inflight_path(cfg6, "nas"))
    and not recovery.kept_paths(cfg6, "nas"))
page = render(cfg6, Daemon(["nginx"]), ["nginx"],
              remote=("nas", Daemon(NAMES), RUNNING))
checks["once nas answers, the web_old its journal names is not offered "
       "docker rm"] = not offers_rm(page, "web_old")
checks["…it is on the kept card, with the host"] = (
    "<code>web_old @nas</code>" in page)

d7 = tempfile.mkdtemp()
cfg7 = _config(d7)
with open(recovery.inflight_path(cfg7, "local"), "w", encoding="utf-8") as f:
    json.dump({"name": "web", "old_name": "web_old", "host": "local",
               "ts": time.time(), "id": "sha-orig"}, f)
page = render(cfg7, Daemon(NAMES), RUNNING)
checks["the local journal left for the next start holds its web_old too"] = (
    not offers_rm(page, "web_old") and "<code>web_old</code>" in page)

# An earlier version's note for another host in the local journal (one
# `_hand_on_legacy_note` could not move) says nothing about this host.
d8 = tempfile.mkdtemp()
cfg8 = _config(d8)
with open(recovery.inflight_path(cfg8, "local"), "w", encoding="utf-8") as f:
    json.dump({"name": "web", "old_name": "web_old", "host": "nas",
               "ts": time.time()}, f)
page = render(cfg8, Daemon(NAMES), RUNNING)
checks["another host's note in the local journal leaves this host's "
       "web_old a leftover"] = offers_rm(page, "web_old")

# ── a note whose update sent no rename ───────────────────────────────
# Cut off at or right after the stop: the `<name>_old` there is an
# earlier run's, not the container this update started from. Recovery
# and the next update's hold both treat it as a leftover, and the kept
# card would say it is what an update started from.
d9 = tempfile.mkdtemp()
cfg9 = _config(d9)
write_note(cfg9, "web", id="sha-web", rename_sent=False, ran=True)
page = render(cfg9, Daemon(NAMES), RUNNING)
checks["a note that sent no rename does not put web_old on the kept card"] = (
    "<code>web_old</code>" not in page)
checks["…it stays a leftover with the command, as recovery reads it"] = (
    offers_rm(page, "web_old"))

# ── an update whose rename of web did not happen ─────────────────────
# Its `rm -f web_old` before the rename is not read; where the daemon
# refused it, the rename fails, web is started again, and the original
# the start named is still there as web_old.
def unrenamed(probe):
    """A start names both (kept_both); then a later update of web whose
    rename did not happen and that starts web again. `probe`: what the
    host says of each name's Id afterwards. Returns (the update's words,
    what is remembered, the page)."""
    d = tempfile.mkdtemp()
    cfg = _config(d)
    p = write_note(cfg, "web", id="sha-new-never-ran")
    recovery.recover_interrupted_update(
        cfg, Inspector({"web": "sha-other", "web_old": "sha-orig"}, {}),
        None, host="local", path=p, names=lambda: set(NAMES))
    uc = UpdateChecker(cfg, backend=Inspector({}, {}))
    uc._probe_id = lambda n: probe.get(n)
    uc._start_and_look = lambda n: True
    words = uc._unrenamed_words("web", "web_old", "web:1", True, "sha-other")
    return (words, recovery.said_original(cfg, "local", "web"),
            render(cfg, Daemon(NAMES), RUNNING))


words, kept, page = unrenamed({"web": "sha-other", "web_old": "sha-orig"})
checks["(the update says web was not renamed and runs again)"] = (
    "runs again" in words)
checks["an update that did not rename web keeps what the start remembered "
       "while web_old is there"] = kept == "web_old"
checks["…so web_old is still not offered docker rm"] = (
    not offers_rm(page, "web_old"))
words, kept, page = unrenamed({"web": "sha-other"})
checks["…also where the host does not say whether web_old is there"] = (
    kept == "web_old")
words, kept, page = unrenamed({"web": "sha-other", "web_old": ""})
checks["…and forgets it once the host says web_old is gone"] = kept == ""

# Where nothing is remembered, that end asks the host no more than it did.
_uc = UpdateChecker(_config(tempfile.mkdtemp()), backend=Inspector({}, {}))
_asked = []
_uc._probe_id = lambda n: _asked.append(n) or "sha"
_uc._drop_kept("web", old_name="web_old")
checks["…and asks the host nothing where nothing is remembered"] = (
    not _asked)

# ── A1: the start's note and its marker, written in the right order ──
# The note is dropped only after the marker is on disk: where the marker
# cannot be written (a full disk), the note stays, so the page and the
# next update still hold web_old. Measured on 974813e: the note went
# first, the write failed, and the page offered `docker rm web_old`.
import errno  # noqa: E402
import container_store  # noqa: E402

_aw = container_store.atomic_write_json


def _full_disk(path, *a, **kw):
    if "said_original" in str(path):
        raise OSError(errno.ENOSPC, "No space left on device")
    return _aw(path, *a, **kw)


for _label, _note, _ids, _run, _journal, _stays, _key in (
        ("kept_both", {"name": "web", "id": "sha-new-never-ran"},
         {"web": "sha-other", "web_old": "sha-orig"}, {}, False, None,
         "recovery_kept_both"),
        ("kept_both carried",
         {"name": "web", "id": "sha-new", "backup_id": "sha-orig"},
         {"web": "sha-new", "web_old": "sha-orig"}, {"web": False}, False,
         None, "recovery_kept_both"),
        ("rollback_unfinished",
         {"name": "web", "id": "sha-orig", "failed": True},
         {"web": "sha-new-broken", "web_old": "sha-orig"}, {}, False, None,
         "recovery_rollback_unfinished"),
        ("new_not_running",
         {"name": "web", "old_name": "web_old", "host": "local",
          "ts": time.time(), "id": "sha-orig"},
         {}, {}, True, (False, "restarting"), "recovery_new_not_running"),
        ("kept_running_beside (ran)",
         {"name": "web", "id": "sha-new", "backup_id": "sha-orig",
          "ran": True},
         {"web": "sha-new", "web_old": "sha-orig"}, {"web": True}, False,
         None, "recovery_kept_running_beside")):
    container_store.atomic_write_json = _full_disk
    try:
        said, gone, page, _c, _b = after_start(
            _label, _note, ids=_ids, running=_run, path_is_journal=_journal,
            stays=_stays)
    finally:
        container_store.atomic_write_json = _aw
    checks[f"{_label}: the marker cannot be written, the start still says "
           f"so"] = said.startswith(_key)
    checks[f"{_label}: …and the note stays, so web_old is not offered "
           f"docker rm"] = (not gone and not offers_rm(page, "web_old"))

# The same where the start of web gets no answer (the host does not say
# whether it runs): the note stays for the next start, which says it
# again, so the marker written first is taken back.
said, gone, page, cfg_na, _b = after_start(
    "kept_running_beside, no answer",
    {"name": "web", "id": "sha-new", "backup_id": "sha-orig", "ran": True},
    ids={"web": "sha-new", "web_old": "sha-orig"}, running={})
checks["(the host said nothing about web: the note stays)"] = (
    said.startswith("recovery_host_unreachable") and not gone)
checks["…and nothing is remembered yet, the next start names it"] = (
    recovery.said_original(cfg_na, "local", "web") == "")
checks["…while web_old is still not offered docker rm"] = (
    not offers_rm(page, "web_old"))

# ── A1: one marker file per host and container ───────────────────────
_mc = _config(tempfile.mkdtemp())
checks["the marker of nas / lan.web and of nas.lan / web are two files"] = (
    recovery.said_path(_mc, "nas", "lan.web")
    != recovery.said_path(_mc, "nas.lan", "web"))
recovery._said_both(_mc, "nas", "lan.web", "lan.web_old")
recovery._said_both(_mc, "nas.lan", "web", "web_old")
checks["…and both are read back"] = (
    recovery.said_original(_mc, "nas", "lan.web") == "lan.web_old"
    and recovery.said_original(_mc, "nas.lan", "web") == "web_old")
checks["a name the file name cannot hold does not share a file with "
       "another"] = (
    recovery.said_path(_mc, "a:b", "web") != recovery.said_path(
        _mc, "a_b", "web"))

# ── A1: the same name kept on one host and left over on another ──────
# The kept card names web_old (kept on this host) while the command
# line told the reader to remove `web_old` — which, on this host, is the
# kept one. A leftover whose name is kept elsewhere is marked with its
# host, and a name that is not ambiguous stays as it was.
d_c = tempfile.mkdtemp()
cfg_c = _config(d_c)
write_note(cfg_c, "web", id="sha-orig")
page = render(cfg_c, Daemon(["nginx", "nginx_old", "web", "web_old"]),
              ["nginx", "web"],
              remote=("nas", Daemon(["web", "web_old", "app", "app_old"]),
                      ["web", "app"]))
_cmds = [l for l in page.split("\n") if "docker rm " in l]
checks["kept on this host, a leftover with the same name on nas: the kept "
       "card names it"] = "<code>web_old</code>" in page
checks["…the nas one is named with its host, in no command"] = (
    "<code>web_old @nas</code>" in page
    and not any("web_old" in l for l in _cmds))
checks["…and no `# @` shell comment is offered"] = "# @" not in page
checks["…while names that are not ambiguous stay in one command"] = any(
    "nginx_old" in l and "app_old" in l and "# @" not in l for l in _cmds)

d_c2 = tempfile.mkdtemp()
cfg_c2 = _config(d_c2)
_p = recovery.kept_path(cfg_c2, "nas", "web")
with open(_p, "w", encoding="utf-8") as f:
    json.dump({"name": "web", "old_name": "web_old", "host": "nas",
               "ts": time.time()}, f)
page = render(cfg_c2, Daemon(["web", "web_old"]), ["web"],
              remote=("nas", Daemon(["web", "web_old"]), ["web"]))
_cmds = [l for l in page.split("\n") if "docker rm " in l]
checks["kept on nas, a leftover with the same name here: the command "
       "removes this host's own"] = any(
    "docker rm web_old" in l and "@" not in l for l in _cmds)
checks["…and the kept one is on the card, with its host"] = (
    "<code>web_old @nas</code>" in page)

# A kept original here while `web` is not running here: nas's leftover of
# the same name must not land in the command, which names no host.
for _how in ("a kept note", "the start's marker"):
    d_n = tempfile.mkdtemp()
    cfg_n = _config(d_n)
    if _how == "a kept note":
        write_note(cfg_n, "web", id="sha-orig")
    else:
        recovery._said_both(cfg_n, "local", "web", "web_old")
    page = render(cfg_n, Daemon(["nginx", "web_old"]), ["nginx"],
                  remote=("nas", Daemon(["web", "web_old"]), ["web"]))
    _cmds = [l for l in page.split("\n") if "docker rm " in l]
    checks[f"{_how} for web here, web not running here, a leftover web_old "
           f"on nas: no command names web_old"] = (
        not any("web_old" in l for l in _cmds))
    checks[f"…the nas one is named with its host ({_how})"] = (
        "<code>web_old @nas</code>" in page)

# ── A1: the list view shows the same cards ───────────────────────────
class _MajorStore(_Store):
    def get_pending_major(self):
        return {"web": {"old_version": "1.0", "new_version": "2.0"}}


d_l = tempfile.mkdtemp()
cfg_l = _config(d_l)
cfg_l.status_view = "list"
write_note(cfg_l, "web", id="sha-orig")
page = render(cfg_l, Daemon(NAMES), RUNNING, store=_MajorStore())
checks["list view: the leftover card with its command"] = (
    LEFT in page and offers_rm(page, "nginx_old"))
checks["list view: the kept card, web_old not offered docker rm"] = (
    KEPT in page and "<code>web_old</code>" in page
    and not offers_rm(page, "web_old"))
checks["list view: the major-update card"] = (
    en("web_major_pending_title") in page and "/api/major_confirm" in page)
cfg_l.status_view = "table"
_tbl = render(cfg_l, Daemon(NAMES), RUNNING, store=_MajorStore())
checks["…and the table view has the same three cards"] = (
    LEFT in _tbl and KEPT in _tbl
    and en("web_major_pending_title") in _tbl)

# ── rendering stays a read ───────────────────────────────────────────
d4 = tempfile.mkdtemp()
cfg4 = _config(d4)
write_note(cfg4, "web", id="sha-orig")
daemon = Daemon(NAMES)
before = sorted(os.listdir(d4))
render(cfg4, daemon, RUNNING)
checks["rendering sends the daemon nothing that changes a container"] = (
    not [c for c in daemon.calls if c[:1] and c[0] in TOUCHING])
checks["…and changes nothing in the data directory"] = (
    sorted(os.listdir(d4)) == before)

# ── in the reader's language ─────────────────────────────────────────
de = get_translator("de")
page = render(_config(d4, language="de"), Daemon(NAMES), RUNNING)
checks["the kept card is in the page's language"] = (
    de("web_kept_old_title") in page
    and de("web_kept_old_title") != KEPT
    and de("web_kept_old_self", name="<code>docksentry_old</code>") in page)

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
